import asyncio
import aiohttp
import hashlib
import re
import sys
import gzip
import lzma
import os
import time
import multiprocessing
import signal
from urllib.parse import urljoin, urlparse

# Configuration
# 8 workers * 4 concurrent requests each = 32 requests in flight
NUM_WORKERS = 8
CONCURRENCY_PER_WORKER = 4
LOG_FILE = "failures.log"
DELETION_FILE = "deletion_list.txt"
DEFAULT_ARCH = "amd64"

# Sentinel to signal workers to stop
STOP_SIGNAL = "STOP"

# Regex for parsing sources.list lines
SOURCE_LINE_RE = re.compile(r'^(?:deb\s+)?(?:\[(.*?)\]\s+)?(\S+)\s+(\S+)(?:\s+(.+))?$')

class Repo:
    def __init__(self, uri, suite, components, arch=DEFAULT_ARCH, flat=False):
        self.uri = uri.rstrip('/') + '/'
        self.suite = suite
        self.components = components
        self.arch = arch
        self.flat = flat

    def __repr__(self):
        return f"Repo({self.uri}, {self.suite}, {self.components}, {self.arch})"

def parse_repo_line(line):
    line = line.strip()
    if not line or line.startswith('#'):
        return None

    match = SOURCE_LINE_RE.match(line)
    if not match:
        print(f"Warning: Could not parse line: {line}")
        return None

    options_str, uri, suite, components_str = match.groups()

    arch = DEFAULT_ARCH
    if options_str:
        for opt in options_str.split():
            if opt.startswith('arch='):
                arch = opt.split('=')[1]

    flat = (suite == '/')

    components = []
    if components_str:
        components = components_str.split()

    return Repo(uri, suite, components, arch, flat)

async def fetch_file(session, url, compression=None):
    try:
        async with session.get(url) as response:
            if response.status != 200:
                return None, f"HTTP {response.status}"
            content = await response.read()

            if compression == 'gzip':
                content = gzip.decompress(content)
            elif compression == 'xz':
                content = lzma.decompress(content)

            return content.decode('utf-8', errors='ignore'), None
    except Exception as e:
        return None, str(e)

def parse_release_file(content):
    hashes = {}
    current_section = None

    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue

        if line.endswith(':'):
            header = line[:-1].upper()
            if header in ['SHA256', 'SHA1', 'MD5SUM']:
                current_section = header
            else:
                current_section = None
            continue

        if current_section and len(line.split()) >= 3:
            parts = line.split()
            hash_val = parts[0]
            size = parts[1]
            filename = parts[2]

            if filename not in hashes:
                hashes[filename] = {}
            hashes[filename][current_section] = hash_val

    return hashes

def parse_packages_file(content):
    packages = []
    current_pkg = {}

    for line in content.splitlines():
        if not line.strip():
            if current_pkg:
                if 'Filename' in current_pkg:
                    packages.append(current_pkg)
                current_pkg = {}
            continue

        if line[0].isspace():
            continue

        parts = line.split(':', 1)
        if len(parts) == 2:
            key = parts[0].strip()
            value = parts[1].strip()
            current_pkg[key] = value

    if current_pkg and 'Filename' in current_pkg:
        packages.append(current_pkg)

    return packages

# --- Worker Process Logic ---

async def worker_fetch_task(session, pkg, result_queue):
    url = pkg['__url']
    expected_sha256 = pkg.get('SHA256')
    expected_md5 = pkg.get('MD5sum')

    if not expected_sha256 and not expected_md5:
        return

    try:
        async with session.get(url) as response:
            if response.status != 200:
                result_queue.put(('DOWNLOAD_FAIL', url, f"HTTP_{response.status}"))
                return

            sha256_hash = hashlib.sha256()
            md5_hash = hashlib.md5()

            # Larger chunk size for higher throughput
            while True:
                chunk = await response.content.read(256*1024)
                if not chunk:
                    break
                sha256_hash.update(chunk)
                if expected_md5:
                    md5_hash.update(chunk)

            actual_sha256 = sha256_hash.hexdigest()
            failed = False

            if expected_sha256 and actual_sha256 != expected_sha256:
                result_queue.put(('HASH_MISMATCH', url, f"Expected_SHA256:{expected_sha256} Actual:{actual_sha256}"))
                failed = True

            if not failed and expected_md5:
                actual_md5 = md5_hash.hexdigest()
                if actual_md5 != expected_md5:
                    result_queue.put(('HASH_MISMATCH', url, f"Expected_MD5:{expected_md5} Actual:{actual_md5}"))
                    failed = True

            if not failed:
                result_queue.put(('OK', url, None))

    except Exception as e:
        result_queue.put(('ERROR', url, str(e)))

async def worker_loop(work_queue, result_queue):
    # Set up asyncio session
    connector = aiohttp.TCPConnector(limit=CONCURRENCY_PER_WORKER, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:
        pending = set()
        loop = asyncio.get_running_loop()

        while True:
            # If we have capacity, fetch more work
            while len(pending) < CONCURRENCY_PER_WORKER:
                # Run the blocking queue.get() in a separate thread so we don't block the event loop
                # This allows other tasks to proceed while we wait for work
                try:
                    item = await loop.run_in_executor(None, work_queue.get)
                except Exception:
                    # Should handle potential shutdown errors if queue is closed
                    return

                if item == STOP_SIGNAL:
                    # Wait for pending and exit
                    if pending:
                        await asyncio.gather(*pending)
                    return

                # Create task
                task = asyncio.create_task(worker_fetch_task(session, item, result_queue))
                pending.add(task)
                task.add_done_callback(pending.discard)

            # Wait for at least one task to complete to free up a slot
            if pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)

def worker_main(work_queue, result_queue):
    # Ignore SIGINT in workers, let main process handle it
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        asyncio.run(worker_loop(work_queue, result_queue))
    except Exception as e:
        print(f"Worker crashed: {e}")

# --- Logger Process Logic ---

def logger_main(result_queue):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with open(LOG_FILE, 'w') as log_handle, open(DELETION_FILE, 'w') as del_handle:
        while True:
            result = result_queue.get()
            if result == STOP_SIGNAL:
                break

            type_, url, msg = result

            if type_ == 'OK':
                print(f"OK: {url}")
            elif type_ == 'DOWNLOAD_FAIL':
                print(f"HTTP_FAIL: {url} {msg}")
                log_handle.write(f"DOWNLOAD_FAIL {url} {msg}\n")
                log_handle.flush()
            elif type_ == 'HASH_MISMATCH':
                print(f"FAIL: {url}")
                log_handle.write(f"HASH_MISMATCH {url} {msg}\n")
                log_handle.flush()
                # Write to deletion list
                try:
                    parsed = urlparse(url)
                    rel_path = parsed.path.lstrip('/')
                    del_handle.write(f"{rel_path}\n")
                    del_handle.flush()
                except:
                    pass
            elif type_ == 'ERROR':
                print(f"ERROR: {url} {msg}")
                log_handle.write(f"ERROR {url} {msg}\n")
                log_handle.flush()

# --- Main Process Logic ---

async def get_repo_targets(repo, release_hashes):
    """Identify which Packages index files to fetch based on the Release file."""
    targets = []

    if repo.flat:
        # Flat repo handling
        candidates = ['Packages.xz', 'Packages.gz', 'Packages']
        for c in candidates:
            if c in release_hashes:
                targets.append((c, release_hashes[c]))
                break
    else:
        # Standard dists/suite/component handling
        components = repo.components if repo.components else ['']
        for comp in components:
            prefix = f"{comp}/binary-{repo.arch}/" if comp else f"binary-{repo.arch}/"
            # Support repositories that might not strictly follow standard layout if components are empty
            if not repo.components:
                 prefix = f"binary-{repo.arch}/"

            candidates = ['Packages.xz', 'Packages.gz', 'Packages']
            found = False
            for name in candidates:
                full_path = prefix + name
                if full_path in release_hashes:
                    targets.append((full_path, release_hashes[full_path]))
                    found = True
                    break

            if not found:
                print(f"Warning: Could not find Packages index for {repo.uri} {repo.suite} {comp}")

    return targets

async def process_one_repo(session, repo, work_queue):
    """Process a single repository: fetch release, parse, fetch indices, queue packages."""
    print(f"Processing metadata for {repo}")

    # Determine base URLs
    if repo.flat:
        dist_base = repo.uri
        release_urls = [urljoin(repo.uri, 'InRelease'), urljoin(repo.uri, 'Release')]
    else:
        dist_base = urljoin(repo.uri, f"dists/{repo.suite}/")
        release_urls = [urljoin(dist_base, 'InRelease'), urljoin(dist_base, 'Release')]

    # Fetch Release File
    content = None
    for url in release_urls:
        content, error = await fetch_file(session, url)
        if content:
            break

    if not content:
        print(f"Failed to fetch Release file for {repo.uri}")
        return

    # Parse Release File
    file_hashes = parse_release_file(content)

    # Determine what to fetch
    targets = await get_repo_targets(repo, file_hashes)

    # Fetch and Process Indices
    for path, meta in targets:
        full_url = urljoin(dist_base, path)
        print(f"Fetching package index: {full_url}")

        comp_type = None
        if path.endswith('.gz'): comp_type = 'gzip'
        elif path.endswith('.xz'): comp_type = 'xz'

        pkg_content, err = await fetch_file(session, full_url, compression=comp_type)
        if not pkg_content:
            print(f"Failed to fetch {full_url}: {err}")
            continue

        packages = parse_packages_file(pkg_content)
        print(f"  + Queuing {len(packages)} packages from {path}...")

        for pkg in packages:
            pkg['__url'] = urljoin(repo.uri, pkg['Filename'])
            work_queue.put(pkg)

async def metadata_fetcher(session, repos, work_queue):
    print("Fetching repository metadata...")
    for repo in repos:
        await process_one_repo(session, repo, work_queue)

async def main():
    if len(sys.argv) < 2:
        print("Usage: python deb_verify.py <repos_file>")
        sys.exit(1)

    repo_file = sys.argv[1]
    repos = []
    with open(repo_file, 'r') as f:
        for line in f:
            repo = parse_repo_line(line)
            if repo:
                repos.append(repo)

    # Managed Queues
    # Use Manager().Queue() or just multiprocessing.Queue().
    # Standard Queue is fine for parent<->child communication on Linux (pipes)
    work_queue = multiprocessing.Queue(maxsize=100000)
    result_queue = multiprocessing.Queue()

    # Start Logger
    logger = multiprocessing.Process(target=logger_main, args=(result_queue,))
    logger.start()

    # Start Workers
    workers = []
    print(f"Starting {NUM_WORKERS} worker processes...")
    for _ in range(NUM_WORKERS):
        p = multiprocessing.Process(target=worker_main, args=(work_queue, result_queue))
        p.start()
        workers.append(p)

    # Fetch Metadata (using a local session)
    async with aiohttp.ClientSession() as session:
        await metadata_fetcher(session, repos, work_queue)

    print("Metadata fetch complete. Waiting for workers to finish...")

    # Send stop signals
    for _ in range(NUM_WORKERS):
        work_queue.put(STOP_SIGNAL)

    for p in workers:
        p.join()

    print("Workers finished. Stopping logger...")
    result_queue.put(STOP_SIGNAL)
    logger.join()
    print("Done.")

if __name__ == "__main__":
    # Required for some platforms, good practice
    # multiprocessing.set_start_method('spawn')
    # Linux uses fork by default which is faster, but can be tricky with asyncio.
    # Since we create the loop INSIDE the worker, fork is fine and usually preferred.

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user. Exiting...")
        # Processes are daemon=False by default, so we should terminate them
        # But this is a simple script, Linux kernel will clean up usually.
