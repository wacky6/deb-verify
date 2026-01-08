# Debian Repository Validator

This tool validates the integrity of Debian package repositories by verifying that all referenced `.deb` files exist and match their expected hashes (SHA256/MD5).

## Features

- **High Performance**: Uses `asyncio` and `multiprocessing` to saturate network links (up to 10Gbps).
- **Comprehensive Validation**: Checks both existence and cryptographic hashes of packages.
- **Reporting**: Generates a fast failure log (`failures.log`) and a clean deletion list (`deletion_list.txt`) for cleanup scripts.
- **Robust**: Handles HTTP errors, timeouts, and malformed metadata gracefully.

## Setup

1.  **Create a Virtual Environment** (Recommended):
    ```bash
    python3 -m venv venv
    source venv/bin/activate
    ```

2.  **Install Dependencies**:
    ```bash
    pip install -r requirements.txt
    ```

## Usage

1.  **Prepare a Repository List**:
    Create a file (e.g., `repos.txt`) containing standard `sources.list` format entries.
    Example:
    ```
    deb http://archive.ubuntu.com/ubuntu/ jammy main restricted
    deb [arch=amd64] http://security.ubuntu.com/ubuntu jammy-security main
    ```

2.  **Run the Validator**:
    ```bash
    python deb_verify.py repos.txt
    ```

3.  **Check Results**:
    - **Console Output**: Real-time progress and error reporting.
    - **`failures.log`**: Detailed log of all download failures and hash mismatches.
    - **`deletion_list.txt`**: List of relative paths for packages that failed verification (useful for bulk deletion/cleanup).

## configuration

You can adjust concurrency settings in `deb_verify.py` if needed:
- `NUM_WORKERS`: Number of CPU processes (Default: 8)
- `CONCURRENCY_PER_WORKER`: Async requests per worker (Default: 4)

## License

MIT
