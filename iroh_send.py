#!/usr/bin/env python3
"""
Self-contained file transfer script using prime-iroh.

Requirements for uv run:
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "prime-iroh>=0.3.1",
#     "fire",
#     "tqdm",
#     "cryptography",
# ]
# ///

Usage:
    # Receiver mode (no files specified)
    uv run iroh_send.py

    # Sender mode (files/directories specified)
    uv run iroh_send.py file1.txt dir1/ file2.py
"""

import os
import sys
import json
import time
import hashlib
import hmac
import gzip
import tempfile
import shutil
import logging
from pathlib import Path
from typing import List, Dict, Any, Tuple

import fire
from tqdm import tqdm
from prime_iroh import Node
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Version of the protocol - sender and receiver must match
VERSION = "3.0.0"

# scrypt parameters for stretching the token: 64 MiB and about 0.2 s per derivation,
# so that guessing a weak token from an observed node ID or recorded traffic is slow
KDF_SALT = b"iroh_send-v3"
KDF_N = 2**16
KDF_R = 8
KDF_MAXMEM = 2**27

# Length of the random value each side contributes to the session key
SESSION_NONCE_LEN = 32

# Chunk size for file transfers (5 MB) - files are sent/received in chunks to allow streaming
CHUNK_SIZE = 1024 * 1024 * 5


def parse_size(size_str: str) -> int:
    """Parse size string like '1k', '1.5m', '3g' into bytes.

    Supports suffixes: k/K (kilobytes), m/M (megabytes), g/G (gigabytes).
    Plain numbers without suffix are treated as bytes.

    Parameters
    ----------
    size_str : str
        Size string to parse (e.g., "1k", "1.5M", "3.0g", "1024")

    Returns
    -------
    int
        Size in bytes

    Raises
    ------
    ValueError
        If size string format is invalid
    """
    size_str = size_str.strip()

    # Check if there's a suffix
    if size_str and size_str[-1].lower() in ("k", "m", "g"):
        suffix = size_str[-1].lower()
        number_str = size_str[:-1]
    else:
        # No suffix, treat as bytes
        try:
            return int(float(size_str))
        except ValueError:
            raise ValueError(f"Invalid size format: {size_str}")

    # Parse the number part
    try:
        number = float(number_str)
    except ValueError:
        raise ValueError(f"Invalid size format: {size_str}")

    # Convert to bytes based on suffix - k=1024, m=1024^2, g=1024^3
    multipliers = {
        "k": 1024,
        "m": 1024 * 1024,
        "g": 1024 * 1024 * 1024,
    }

    return int(number * multipliers[suffix])


def derive_secrets(token: str) -> Tuple[int, int, bytes]:
    """Derive the node seeds and the encryption key from the token.

    prime-iroh only accepts a 64 bit seed for the node key pair, and node IDs are
    published through discovery, so the node identity alone is not a strong secret.
    Confidentiality and authenticity therefore rest on a separate 256 bit key that
    never leaves the machine. Everything comes from one scrypt master key, so a node
    ID gives no shortcut for guessing the token.

    Returns
    -------
    Tuple[int, int, bytes]
        (sender_seed, receiver_seed, token_key)
    """
    master = hashlib.scrypt(
        token.encode(),
        salt=KDF_SALT,
        n=KDF_N,
        r=KDF_R,
        p=1,
        maxmem=KDF_MAXMEM,
        dklen=32,
    )

    def subkey(label: bytes) -> bytes:
        return hmac.new(master, label, hashlib.sha256).digest()

    sender_seed = int.from_bytes(subkey(b"sender seed")[:8], byteorder="big")
    receiver_seed = int.from_bytes(subkey(b"receiver seed")[:8], byteorder="big")
    return sender_seed, receiver_seed, subkey(b"token key")


class SecureChannel:
    """AES-256-GCM layer keyed by the token, on top of iroh's own transport.

    iroh's transport relies on elliptic curves (X25519, Ed25519) only, so this layer
    keeps the transfer confidential and authenticated as long as the token is secret,
    even if those curves fall. Each run mixes fresh random values from both sides into
    the key, so reusing a token never reuses a nonce, and a recorded run cannot be
    replayed into a new one. Each direction has its own message counter, so a dropped,
    reordered or replayed message fails decryption.
    """

    def __init__(self, node: Node, token_key: bytes, is_sender: bool, latency: int):
        self.node = node
        self.latency = latency
        self.send_dir = b"\x00" if is_sender else b"\x01"
        self.recv_dir = b"\x01" if is_sender else b"\x00"
        self.send_counter = 0
        self.recv_counter = 0

        # Exchange random session nonces (they need not be secret)
        own_nonce = os.urandom(SESSION_NONCE_LEN)
        send_work = node.isend(msg=own_nonce, tag=0, latency=latency)
        peer_nonce = node.irecv(tag=0).wait()
        send_work.wait()
        if len(peer_nonce) != SESSION_NONCE_LEN:
            self._fail("unexpected handshake message")

        sender_nonce, receiver_nonce = (
            (own_nonce, peer_nonce) if is_sender else (peer_nonce, own_nonce)
        )
        session_key = hmac.new(
            token_key, b"session" + sender_nonce + receiver_nonce, hashlib.sha256
        ).digest()
        self.aead = AESGCM(session_key)

    def _fail(self, reason: str):
        print(
            f"ERROR: secure channel failed ({reason}). Either the tokens differ, the "
            f"data was tampered with, or the other side does not run version {VERSION}."
        )
        self.node.close()
        sys.exit(1)

    @staticmethod
    def _nonce(direction: bytes, counter: int) -> bytes:
        return direction + b"\x00" * 3 + counter.to_bytes(8, byteorder="big")

    def send(self, data: bytes):
        ciphertext = self.aead.encrypt(
            self._nonce(self.send_dir, self.send_counter), data, None
        )
        self.send_counter += 1
        self.node.isend(msg=ciphertext, tag=0, latency=self.latency).wait()

    def recv(self) -> bytes:
        ciphertext = self.node.irecv(tag=0).wait()
        try:
            data = self.aead.decrypt(
                self._nonce(self.recv_dir, self.recv_counter), ciphertext, None
            )
        except InvalidTag:
            self._fail("authentication failed")
        self.recv_counter += 1
        return data


def is_safe_relative_path(path) -> bool:
    """Return True if a path sent by the peer stays inside the current directory.

    Refuses absolute paths, '..' components, and anything that resolves outside
    the current directory (for example through an existing symlink).
    """
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    candidate = Path(path)
    if candidate.is_absolute() or ".." in candidate.parts:
        return False
    cwd = Path.cwd().resolve()
    return (cwd / candidate).resolve().is_relative_to(cwd)


def get_node_id_from_seed(seed: int) -> str:
    """Get the peer ID that would be generated from a given seed."""
    # Create temporary node to get its peer ID
    temp_node = Node.with_seed(num_streams=1, seed=seed)
    node_id = temp_node.node_id()
    temp_node.close()
    return node_id


def establish_connection(node: Node, node_id: str, num_retries: int = 30) -> bool:
    """Establish connection to peer and wait until ready.

    Parameters
    ----------
    node : Node
        The node to establish connection from
    node_id : str
        The peer ID to connect to
    num_retries : int, optional
        Number of connection retries and also seconds to wait for ready state, by default 30

    Returns
    -------
    bool
        True if connection established and ready, False if timed out
    """
    print(f"Connecting to peer {node_id[:16]}...")
    node.connect(peer_id_str=node_id, num_retries=num_retries)

    start_time = time.time()
    while not node.is_ready():
        if time.time() - start_time > num_retries:
            return False
        time.sleep(0.1)

    print("Connected to peer!")
    return True


def main(*files, verbose: bool = False, latency: int = 100, chunk_size: str = "5m"):
    """Main entry point for iroh_send script.

    Parameters
    ----------
    *files : str
        Files or directories to send (sender mode). If empty, runs in receiver mode.
    verbose : bool, optional
        Enable verbose debug logging, by default False
    latency : int, optional
        Latency parameter for send operations in milliseconds, by default 100
    chunk_size : str, optional
        Chunk size for file transfers (e.g., "1k", "1.5m", "3g"), by default "5m"
    """
    # Initialize logging with appropriate level based on verbose flag
    log_level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=log_level, format="%(asctime)s - %(levelname)s - %(message)s"
    )
    logger = logging.getLogger(__name__)

    if verbose:
        logger.debug("Verbose mode enabled")
        logger.debug(f"Python version: {sys.version}")
        logger.debug(f"Working directory: {os.getcwd()}")

    # Get token from environment
    token = os.getenv("IROH_SEND_TOKEN")
    if not token:
        print("ERROR: IROH_SEND_TOKEN environment variable not set")
        sys.exit(1)

    # Parse chunk size - this determines how files are split into chunks for transfer
    try:
        chunk_size_bytes = parse_size(chunk_size)
        logger.debug(f"Chunk size: {chunk_size_bytes} bytes ({chunk_size})")
    except ValueError as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    # Determine mode based on arguments
    if not files:
        print("Running in receiver mode...")
        # Warn if chunk_size was specified - receiver ignores it as chunk size comes from sender's metadata
        if chunk_size != "5m":
            logger.warning(
                f"WARNING: chunk_size parameter ('{chunk_size}') is ignored in receiver mode. "
                "Chunk size is determined by the sender."
            )
        receiver_mode(token, verbose)
    else:
        print(f"Running in sender mode with {len(files)} items...")
        sender_mode(token, list(files), verbose, latency, chunk_size_bytes)


def receiver_mode(token: str, verbose: bool = False):
    """Run in receiver mode - wait for files.

    Parameters
    ----------
    token : str
        Connection token for deriving seeds
    verbose : bool, optional
        Enable verbose debug logging, by default False
    """
    logger = logging.getLogger(__name__)

    sender_seed, receiver_seed, token_key = derive_secrets(token)

    sender_node_id = get_node_id_from_seed(sender_seed)
    logger.debug(f"Sender node ID: {sender_node_id}")

    # Initialize receiver node
    logger.debug("Initializing receiver node...")
    node = Node.with_seed(1, seed=receiver_seed)
    receiver_node_id = node.node_id()
    print(f"Receiver node ID: {receiver_node_id}")
    logger.debug(f"Full receiver node ID: {receiver_node_id}")

    # Connect to sender
    logger.debug(f"Attempting to connect to sender: {sender_node_id}")
    if not establish_connection(node=node, node_id=sender_node_id, num_retries=30):
        print("ERROR: Failed to connect to sender")
        node.close()
        sys.exit(1)

    channel = SecureChannel(node, token_key, is_sender=False, latency=100)
    print("Receiver ready - waiting for metadata...")

    # Receive metadata
    logger.debug("Starting metadata receive...")
    metadata_bytes = channel.recv()
    logger.debug(f"Received {len(metadata_bytes)} bytes of metadata")

    metadata_wrapper = json.loads(metadata_bytes.decode("utf-8"))
    logger.debug(f"Parsed metadata wrapper: {metadata_wrapper}")
    logger.debug(f"Metadata wrapper type: {type(metadata_wrapper)}")

    # Print metadata for visibility regardless of verbose mode
    metadata_json = json.dumps(metadata_wrapper)
    print(f"Metadata JSON ({len(metadata_bytes)} bytes): {metadata_json}")

    # Type checking to ensure metadata_wrapper is a dict - this validates JSON structure
    if not isinstance(metadata_wrapper, dict):
        print(
            f"ERROR: Expected metadata_wrapper to be dict, got {type(metadata_wrapper)}"
        )
        print(f"Metadata wrapper content: {metadata_wrapper}")
        node.close()
        sys.exit(1)

    # Check version compatibility - version mismatch causes immediate crash to prevent protocol errors
    received_version = metadata_wrapper.get("version")
    if received_version != VERSION:
        print(
            f"ERROR: Version mismatch! Receiver version: {VERSION}, Sender version: {received_version}"
        )
        node.close()
        sys.exit(1)

    metadata = metadata_wrapper["items"]
    logger.debug(f"Metadata items type: {type(metadata)}")

    # Type checking to ensure items is a list - this validates JSON structure
    if not isinstance(metadata, list):
        print(f"ERROR: Expected metadata['items'] to be list, got {type(metadata)}")
        print(f"Metadata content: {metadata}")
        node.close()
        sys.exit(1)

    print(f"Received metadata for {len(metadata)} items")

    # Type checking to ensure each item is a dict - this validates JSON structure
    for i, item in enumerate(metadata):
        if not isinstance(item, dict):
            print(f"ERROR: Expected metadata item {i} to be dict, got {type(item)}")
            print(f"Item content: {item}")
            node.close()
            sys.exit(1)
        if not is_safe_relative_path(item.get("path")):
            print(f"ERROR: Refusing unsafe path from sender: {item.get('path')!r}")
            node.close()
            sys.exit(1)

    # Check if any files already exist
    logger.debug("Checking if any destination paths already exist...")
    for item in metadata:
        path = Path(item["path"])
        logger.debug(f"Checking path: {path}")
        if path.exists():
            print(f"ERROR: File already exists: {path}")
            node.close()
            sys.exit(1)

    print("All paths clear - ready to receive files")

    # Calculate total size for progress bar
    total_size = sum(item["size"] for item in metadata)
    logger.debug(
        f"Total size to receive: {total_size} bytes ({total_size / 1024 / 1024:.2f} MB)"
    )

    # Receive files with progress bar
    with tqdm(total=total_size, unit="B", unit_scale=True, desc="Receiving") as pbar:
        for i, item in enumerate(metadata):
            path = Path(item["path"])
            logger.debug(f"Receiving item {i + 1}/{len(metadata)}: {path}")

            # Check again that path doesn't exist (safety check)
            if path.exists():
                print(f"ERROR: File created during transfer: {path}")
                node.close()
                sys.exit(1)

            # Create parent directories for final destination
            path.parent.mkdir(parents=True, exist_ok=True)

            # Create temporary file to receive data - writes to temp first for atomicity and safety
            temp_file = tempfile.NamedTemporaryFile(mode="wb", delete=False)
            temp_path = Path(temp_file.name)
            logger.debug(f"Created temporary file: {temp_path}")

            try:
                # Receive and write file in chunks to temporary file
                logger.debug(f"Receiving file in {item['num_chunks']} chunks: {path}")
                file_hasher = hashlib.sha256()

                with temp_file:
                    for chunk_idx in range(item["num_chunks"]):
                        # Receive compressed chunk
                        logger.debug(
                            f"Receiving chunk {chunk_idx + 1}/{item['num_chunks']}"
                        )
                        compressed_chunk = channel.recv()
                        logger.debug(
                            f"Received {len(compressed_chunk)} compressed bytes"
                        )

                        # Decompress chunk using gzip
                        chunk_data = gzip.decompress(compressed_chunk)
                        chunk_size = len(chunk_data)
                        logger.debug(f"Decompressed to {chunk_size} bytes")

                        # Write chunk to temporary file
                        temp_file.write(chunk_data)

                        # Update hash with chunk data
                        file_hasher.update(chunk_data)

                        # Update progress bar with uncompressed chunk size
                        pbar.update(chunk_size)
                        pbar.set_postfix(
                            file=str(path),
                            chunk=f"{chunk_idx + 1}/{item['num_chunks']}",
                        )

                logger.debug(f"Wrote complete file to temp: {temp_path}")

                # Verify SHA256 hash to ensure file integrity after transfer
                received_hash = file_hasher.hexdigest()
                expected_hash = item["sha256"]
                logger.debug(
                    f"Hash verification for {path}: received={received_hash}, expected={expected_hash}"
                )
                if received_hash != expected_hash:
                    logger.error(f"Hash mismatch for {path}! Deleting temp file.")
                    temp_path.unlink()  # Delete the corrupted temp file
                    print(f"ERROR: Hash mismatch for {path}!")
                    print(f"  Expected: {expected_hash}")
                    print(f"  Received: {received_hash}")
                    node.close()
                    sys.exit(1)

                # Hash verified - move temp file to final destination atomically
                logger.debug(f"Moving {temp_path} to {path}")
                shutil.move(str(temp_path), str(path))
                logger.debug(f"Successfully moved file to: {path}")

            except Exception as e:
                # Clean up temp file on any error
                if temp_path.exists():
                    logger.error(
                        f"Error during transfer, cleaning up temp file: {temp_path}"
                    )
                    temp_path.unlink()
                raise

    # Send acknowledgment to sender so it knows we received everything
    logger.debug("Sending ACK to sender...")
    channel.send(b"ACK")
    logger.debug("ACK sent")

    print("All files received successfully!")
    node.close()


def sender_mode(
    token: str,
    files: List[str],
    verbose: bool = False,
    latency: int = 100,
    chunk_size: int = CHUNK_SIZE,
):
    """Run in sender mode - send files.

    Parameters
    ----------
    token : str
        Connection token for deriving seeds
    files : List[str]
        List of file/directory paths to send
    verbose : bool, optional
        Enable verbose debug logging, by default False
    latency : int, optional
        Latency parameter for send operations in milliseconds, by default 100
    chunk_size : int, optional
        Chunk size in bytes for splitting files, by default CHUNK_SIZE
    """
    logger = logging.getLogger(__name__)

    sender_seed, receiver_seed, token_key = derive_secrets(token)

    receiver_node_id = get_node_id_from_seed(receiver_seed)
    logger.debug(f"Receiver node ID: {receiver_node_id}")

    # Initialize sender node
    logger.debug("Initializing sender node...")
    node = Node.with_seed(num_streams=1, seed=sender_seed)
    sender_node_id = node.node_id()
    print(f"Sender node ID: {sender_node_id}")
    logger.debug(f"Full sender node ID: {sender_node_id}")

    # Connect to receiver
    logger.debug(f"Attempting to connect to receiver: {receiver_node_id}")
    if not establish_connection(node=node, node_id=receiver_node_id, num_retries=30):
        print("ERROR: Failed to connect to receiver")
        node.close()
        sys.exit(1)

    channel = SecureChannel(node, token_key, is_sender=True, latency=latency)
    print(f"Sender ready - preparing metadata for {len(files)} items...")

    # Prepare metadata and calculate sizes
    # Build a mapping from metadata index to original file path for later sending
    file_mapping = []  # List of (original_path, metadata_dict) tuples
    metadata = []
    total_size = 0

    for file_path in files:
        path = Path(file_path)
        logger.debug(f"Processing: {path}")

        if not path.exists():
            print(f"ERROR: File/directory does not exist: {path}")
            node.close()
            sys.exit(1)

        if path.is_dir():
            # Resolve directory name to handle ".", "..", and empty string
            if path.name in (".", "..", ""):
                resolved_name = path.resolve().name
                actual_name = resolved_name if resolved_name else "root"
            else:
                actual_name = path.name

            # Walk directory tree and add each file individually
            logger.debug(f"Walking directory tree: {path}")
            for file_path_obj in path.rglob("*"):
                if file_path_obj.is_file():
                    # Calculate relative path that preserves directory structure
                    relative_path = file_path_obj.relative_to(path.parent)

                    # Read file to get size and hash
                    with open(file_path_obj, "rb") as f:
                        file_data = f.read()
                    # Compute SHA256 hash of the original file data to verify integrity after transfer
                    file_hash = hashlib.sha256(file_data).hexdigest()
                    file_size = len(file_data)

                    logger.debug(
                        f"File {file_path_obj}: {file_size} bytes, SHA256: {file_hash}"
                    )

                    num_chunks = (
                        file_size + chunk_size - 1
                    ) // chunk_size  # Ceiling division
                    meta_item = {
                        "path": str(relative_path),
                        "size": file_size,
                        "sha256": file_hash,
                        "num_chunks": num_chunks,
                    }
                    metadata.append(meta_item)
                    file_mapping.append((file_path_obj, meta_item))
                    total_size += file_size
        else:
            # Resolve file name to handle edge cases
            if path.name in (".", "..", ""):
                resolved_name = path.resolve().name
                actual_name = resolved_name if resolved_name else "root"
            else:
                actual_name = path.name

            # Read file to get size and hash
            with open(path, "rb") as f:
                file_data = f.read()
            # Compute SHA256 hash of the original file data to verify integrity after transfer
            file_hash = hashlib.sha256(file_data).hexdigest()
            file_size = len(file_data)

            logger.debug(f"File {path}: {file_size} bytes, SHA256: {file_hash}")

            num_chunks = (file_size + chunk_size - 1) // chunk_size  # Ceiling division
            meta_item = {
                "path": actual_name,
                "size": file_size,
                "sha256": file_hash,
                "num_chunks": num_chunks,
            }
            metadata.append(meta_item)
            file_mapping.append((path, meta_item))
            total_size += file_size

    # Send metadata with version - version is included to ensure protocol compatibility
    logger.debug(
        f"Total size to send: {total_size} bytes ({total_size / 1024 / 1024:.2f} MB)"
    )
    metadata_wrapper = {"version": VERSION, "items": metadata}
    metadata_json = json.dumps(metadata_wrapper)
    metadata_bytes = metadata_json.encode("utf-8")
    print(f"Metadata JSON ({len(metadata_bytes)} bytes): {metadata_json}")

    logger.debug("Sending metadata...")
    channel.send(metadata_bytes)
    logger.debug("Metadata sent successfully")

    print(f"Metadata sent - ready to send files")

    # Send files with progress bar
    with tqdm(total=total_size, unit="B", unit_scale=True, desc="Sending") as pbar:
        for i, (original_path, meta) in enumerate(file_mapping):
            logger.debug(f"Sending item {i + 1}/{len(file_mapping)}: {original_path}")

            # Send file in chunks
            logger.debug(
                f"Sending file in {meta['num_chunks']} chunks: {original_path}"
            )
            with open(original_path, "rb") as f:
                for chunk_idx in range(meta["num_chunks"]):
                    # Read chunk
                    chunk_data = f.read(chunk_size)
                    actual_chunk_size = len(chunk_data)
                    logger.debug(
                        f"Read chunk {chunk_idx + 1}/{meta['num_chunks']}: {actual_chunk_size} bytes"
                    )

                    # Compress chunk using gzip
                    compressed_chunk = gzip.compress(chunk_data)
                    logger.debug(f"Compressed chunk to {len(compressed_chunk)} bytes")

                    # Send compressed chunk
                    channel.send(compressed_chunk)
                    logger.debug(f"Sent chunk {chunk_idx + 1}/{meta['num_chunks']}")

                    # Update progress bar with uncompressed chunk size
                    pbar.update(actual_chunk_size)
                    pbar.set_postfix(
                        file=meta["path"], chunk=f"{chunk_idx + 1}/{meta['num_chunks']}"
                    )

    # Wait for receiver acknowledgment before closing
    print("Waiting for receiver acknowledgment...")
    logger.debug("Waiting for ACK from receiver...")
    ack_bytes = channel.recv()
    logger.debug(f"Received ACK: {ack_bytes}")

    print("All files sent successfully!")
    node.close()


if __name__ == "__main__":
    fire.Fire(main)
