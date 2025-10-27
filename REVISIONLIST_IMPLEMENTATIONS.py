"""
Reference Implementations for Thread-Safe and Distributed RevisionList

This file contains multiple implementation examples showing different approaches
to solving the thread-safety and distributed coordination problems.
"""

import json
import threading
import time
import random
import uuid
import os
from collections import namedtuple
from contextlib import contextmanager
from typing import Optional, Callable, Tuple, Any

_RevisionEntry = namedtuple("RevisionEntry", "revision time")


# ============================================================================
# TIER 1: Thread-Safe Single Server Implementation
# ============================================================================

class ThreadSafeRevisionList:
    """
    Thread-safe revision list with internal locking.
    Suitable for single-server deployments with multiple threads.
    """

    def __init__(self):
        self._data = []
        self._lock = threading.RLock()  # Reentrant lock for nested calls

    @staticmethod
    def loads(contents):
        ret = ThreadSafeRevisionList()
        data = json.loads(contents)
        with ret._lock:
            ret._data = [_RevisionEntry(e["revision"], e["time"])
                        for e in data["revisions"]]
        return ret

    def dumps(self):
        with self._lock:
            return json.dumps({"revisions": [{"revision": e.revision,
                                             "time": e.time} for e in self._data]})

    def add_revision(self, revision_id):
        """Thread-safe add revision"""
        with self._lock:
            lt = self._latest_revision_unsafe()
            if lt and lt.revision == revision_id:
                # Each uploaded file calls to update the revision
                return False  # No change made
            
            index = self._find_revision_index_unsafe(revision_id)
            if index is not None:
                self._data.pop(index)

            self._data.append(_RevisionEntry(revision_id, self._now()))
            return True  # Change made

    @staticmethod
    def _now():
        """Get current timestamp - static for easy mocking in tests"""
        from conan.internal.util.dates import revision_timestamp_now
        return revision_timestamp_now()

    def latest_revision(self):
        """Thread-safe get latest revision"""
        with self._lock:
            return self._latest_revision_unsafe()

    def _latest_revision_unsafe(self):
        """Internal method - caller must hold lock"""
        if not self._data:
            return None
        return self._data[-1]

    def get_time(self, revision):
        """Thread-safe get revision time"""
        with self._lock:
            tmp = self._find_revision_index_unsafe(revision)
            if tmp is None:
                return None
            return self._data[tmp].time

    def as_list(self):
        """Thread-safe get revision list"""
        with self._lock:
            return list(reversed(self._data))

    def remove_revision(self, revision_id):
        """Thread-safe remove revision"""
        with self._lock:
            index = self._find_revision_index_unsafe(revision_id)
            if index is None:
                return False
            self._data.pop(index)
            return True

    def _find_revision_index_unsafe(self, revision_id):
        """Internal method - caller must hold lock"""
        for i, rev in enumerate(self._data):
            if rev.revision == revision_id:
                return i
        return None

    def __eq__(self, other):
        with self._lock:
            return self.dumps() == other.dumps()


# ============================================================================
# TIER 2: Optimistic Locking with Version Control
# ============================================================================

class VersionedRevisionList:
    """
    RevisionList with version tracking for optimistic locking.
    Enables conflict detection and retry strategies.
    """

    def __init__(self):
        self._data = []
        self._version = 0  # Increment on each modification
        self._lock = threading.RLock()

    @staticmethod
    def loads(contents):
        ret = VersionedRevisionList()
        data = json.loads(contents)
        with ret._lock:
            ret._data = [_RevisionEntry(e["revision"], e["time"])
                        for e in data["revisions"]]
            # Backward compatible - old format has no version
            ret._version = data.get("version", 0)
        return ret

    def dumps(self):
        with self._lock:
            return json.dumps({
                "version": self._version,
                "revisions": [{"revision": e.revision, "time": e.time}
                             for e in self._data]
            })

    def add_revision(self, revision_id):
        """Add revision and increment version on change"""
        with self._lock:
            lt = self._latest_revision_unsafe()
            if lt and lt.revision == revision_id:
                return False  # No change

            index = self._find_revision_index_unsafe(revision_id)
            if index is not None:
                self._data.pop(index)

            self._data.append(_RevisionEntry(revision_id, self._now()))
            self._version += 1
            return True  # Changed

    def get_version(self):
        """Get current version number"""
        with self._lock:
            return self._version

    def latest_revision(self):
        with self._lock:
            return self._latest_revision_unsafe()

    def _latest_revision_unsafe(self):
        if not self._data:
            return None
        return self._data[-1]

    def get_time(self, revision):
        with self._lock:
            tmp = self._find_revision_index_unsafe(revision)
            if tmp is None:
                return None
            return self._data[tmp].time

    def as_list(self):
        with self._lock:
            return list(reversed(self._data))

    def remove_revision(self, revision_id):
        with self._lock:
            index = self._find_revision_index_unsafe(revision_id)
            if index is None:
                return False
            self._data.pop(index)
            self._version += 1
            return True

    def _find_revision_index_unsafe(self, revision_id):
        for i, rev in enumerate(self._data):
            if rev.revision == revision_id:
                return i
        return None

    @staticmethod
    def _now():
        from conan.internal.util.dates import revision_timestamp_now
        return revision_timestamp_now()

    def __eq__(self, other):
        with self._lock:
            return self.dumps() == other.dumps()


# ============================================================================
# Enhanced Storage Adapter with Atomic Operations
# ============================================================================

class AtomicServerDiskAdapter:
    """
    Enhanced disk adapter with atomic read-modify-write operations.
    Prevents race conditions in the read-modify-write cycle.
    """

    def __init__(self, base_url, base_storage_path):
        self.base_url = base_url
        self._store_folder = base_storage_path

    def atomic_update_file(self, path: str, 
                          update_func: Callable[[Optional[str]], Optional[Tuple[str, Any]]], 
                          lock_file: str,
                          timeout: float = 30.0) -> Any:
        """
        Atomically read, modify, and write a file while holding lock.

        Args:
            path: File path to update
            update_func: Function that takes file contents (or None) and returns 
                        tuple of (new_contents, return_value) or None for no-op
            lock_file: Path to lock file
            timeout: Lock timeout in seconds

        Returns:
            Return value from update_func, or None if no update
        """
        import fasteners
        from pathlib import Path

        lock = fasteners.InterProcessLock(lock_file)
        acquired = lock.acquire(timeout=timeout)
        
        if not acquired:
            raise TimeoutError(f"Could not acquire lock for {path}")

        try:
            # Read existing contents
            if os.path.exists(path):
                with open(path, 'r') as f:
                    old_contents = f.read()
            else:
                old_contents = None

            # Apply update function
            result = update_func(old_contents)
            if result is None:
                return None  # No update needed

            new_contents, return_value = result

            # Ensure directory exists
            Path(path).parent.mkdir(parents=True, exist_ok=True)

            # Write atomically using temp file + rename
            temp_path = path + f".tmp.{uuid.uuid4().hex}"
            try:
                with open(temp_path, 'w') as f:
                    f.write(new_contents)
                
                # Sync to disk before rename (ensure durability)
                os.fsync(f.fileno())
                
                # Atomic rename (POSIX guarantees atomicity)
                os.replace(temp_path, path)
            finally:
                # Clean up temp file if rename failed
                if os.path.exists(temp_path):
                    os.unlink(temp_path)

            return return_value

        finally:
            lock.release()

    def read_file(self, path, lock_file):
        """Read file with lock protection"""
        import fasteners
        with fasteners.InterProcessLock(lock_file):
            with open(path) as f:
                return f.read()

    def write_file(self, path, contents, lock_file):
        """Write file with lock protection and atomic rename"""
        import fasteners
        from pathlib import Path

        with fasteners.InterProcessLock(lock_file):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            temp_path = path + f".tmp.{uuid.uuid4().hex}"
            try:
                with open(temp_path, "w") as f:
                    f.write(contents)
                    os.fsync(f.fileno())
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)

    def path_exists(self, path):
        return os.path.exists(path)


# ============================================================================
# TIER 3: Distributed Coordination with Redis
# ============================================================================

class DistributedRevisionStore:
    """
    Distributed revision storage using Redis for coordination.
    Suitable for multi-server deployments.
    """

    def __init__(self, redis_client, file_storage, server_id: str):
        """
        Args:
            redis_client: Redis client instance
            file_storage: File storage adapter
            server_id: Unique identifier for this server instance
        """
        self.redis = redis_client
        self.storage = file_storage
        self.server_id = server_id

    @contextmanager
    def distributed_lock(self, key: str, timeout: int = 10):
        """
        Distributed lock using Redis.
        
        Args:
            key: Lock key
            timeout: Lock timeout in seconds
        """
        lock_key = f"lock:{key}"
        lock_value = f"{self.server_id}:{uuid.uuid4().hex}"
        
        acquired = False
        try:
            # Try to acquire lock with timeout
            end_time = time.time() + timeout
            while time.time() < end_time:
                acquired = self.redis.set(
                    lock_key,
                    lock_value,
                    nx=True,  # Only set if not exists
                    ex=timeout  # Expiry time (auto-release if holder crashes)
                )
                
                if acquired:
                    break
                
                # Wait a bit before retrying
                time.sleep(0.01)
            
            if not acquired:
                raise TimeoutError(f"Could not acquire distributed lock for {key}")

            yield

        finally:
            # Release lock only if we own it (atomic check-and-delete)
            if acquired:
                lua_script = """
                if redis.call("get", KEYS[1]) == ARGV[1] then
                    return redis.call("del", KEYS[1])
                else
                    return 0
                end
                """
                self.redis.eval(lua_script, 1, lock_key, lock_value)

    def update_revision(self, ref, revision_id: str):
        """Update revision with distributed lock"""
        lock_key = self._get_lock_key(ref)
        file_path = self._get_file_path(ref)

        with self.distributed_lock(lock_key):
            # Now safe to read-modify-write across all servers
            if os.path.exists(file_path):
                with open(file_path, 'r') as f:
                    rev_list = ThreadSafeRevisionList.loads(f.read())
            else:
                rev_list = ThreadSafeRevisionList()

            changed = rev_list.add_revision(revision_id)
            
            if changed:
                # Write with temp file + atomic rename
                temp_path = file_path + f".tmp.{uuid.uuid4().hex}"
                with open(temp_path, 'w') as f:
                    f.write(rev_list.dumps())
                    os.fsync(f.fileno())
                os.replace(temp_path, file_path)

            return rev_list

    def _get_lock_key(self, ref):
        """Generate lock key for a reference"""
        return f"revision:{ref.name}:{ref.version}:{ref.user or '_'}:{ref.channel or '_'}"

    def _get_file_path(self, ref):
        """Get file path for revision list"""
        # This would use actual ServerStore logic
        raise NotImplementedError("Implement based on ServerStore")


# ============================================================================
# TIER 4: CRDT-Based Eventual Consistency
# ============================================================================

class CRDTRevisionList:
    """
    Conflict-free Replicated Data Type for revision lists.
    Uses Last-Write-Wins strategy based on logical timestamps.
    Enables eventual consistency without locks.
    """

    def __init__(self, server_id: str):
        # revision_id -> (timestamp, server_id, lamport_clock)
        self._data = {}
        self._lamport_clock = 0
        self._server_id = server_id
        self._lock = threading.RLock()

    @staticmethod
    def loads(contents: str, server_id: str):
        ret = CRDTRevisionList(server_id)
        data = json.loads(contents)
        with ret._lock:
            for entry in data["entries"]:
                ret._data[entry["revision"]] = (
                    entry["time"],
                    entry["server_id"],
                    entry["lamport_clock"]
                )
            ret._lamport_clock = data.get("lamport_clock", 0)
        return ret

    def dumps(self):
        with self._lock:
            entries = [
                {
                    "revision": rev_id,
                    "time": entry[0],
                    "server_id": entry[1],
                    "lamport_clock": entry[2]
                }
                for rev_id, entry in self._data.items()
            ]
            return json.dumps({
                "entries": entries,
                "lamport_clock": self._lamport_clock
            })

    def add_revision(self, revision_id: str, timestamp: float = None):
        """Add revision with automatic conflict resolution"""
        with self._lock:
            self._lamport_clock += 1

            if timestamp is None:
                timestamp = time.time()

            entry = (timestamp, self._server_id, self._lamport_clock)

            # Check if we have this revision
            if revision_id in self._data:
                existing = self._data[revision_id]
                # Keep the one with later timestamp
                if self._compare_entries(entry, existing) > 0:
                    self._data[revision_id] = entry
            else:
                self._data[revision_id] = entry

            return True

    def merge(self, other):
        """
        Merge another CRDT RevisionList (for sync between servers).
        This operation is commutative, associative, and idempotent.
        """
        with self._lock:
            for revision_id, other_entry in other._data.items():
                if revision_id not in self._data:
                    self._data[revision_id] = other_entry
                else:
                    # Keep the one with higher timestamp/clock
                    existing = self._data[revision_id]
                    if self._compare_entries(other_entry, existing) > 0:
                        self._data[revision_id] = other_entry

            # Update lamport clock to maximum
            if other._lamport_clock > self._lamport_clock:
                self._lamport_clock = other._lamport_clock

    def _compare_entries(self, entry1, entry2):
        """Compare two entries, return >0 if entry1 is newer"""
        time1, server1, clock1 = entry1
        time2, server2, clock2 = entry2

        # First compare by timestamp
        if time1 != time2:
            return 1 if time1 > time2 else -1
        
        # Then by lamport clock
        if clock1 != clock2:
            return 1 if clock1 > clock2 else -1
        
        # Finally by server_id as tie-breaker (deterministic)
        if server1 != server2:
            return 1 if server1 > server2 else -1
        
        return 0

    def as_list(self):
        """Return revisions sorted by timestamp (latest first)"""
        with self._lock:
            items = [(entry[0], entry[2], rev_id)
                    for rev_id, entry in self._data.items()]
            items.sort(reverse=True)  # Latest first
            return [rev_id for _, _, rev_id in items]

    def latest_revision(self):
        """Get latest revision"""
        with self._lock:
            if not self._data:
                return None
            
            # Find entry with maximum timestamp/clock
            max_entry = None
            max_rev_id = None
            
            for rev_id, entry in self._data.items():
                if max_entry is None or self._compare_entries(entry, max_entry) > 0:
                    max_entry = entry
                    max_rev_id = rev_id
            
            return _RevisionEntry(max_rev_id, max_entry[0])


# ============================================================================
# Hybrid Approach: Combining Best of All Tiers
# ============================================================================

class HybridRevisionStore:
    """
    Production-ready hybrid approach combining:
    - Local locking for single-process protection
    - File locking for multi-process protection
    - Optional Redis for multi-server coordination
    - Automatic fallback strategies
    - Retry logic with exponential backoff
    """

    def __init__(self, storage_adapter, redis_client=None, server_id=None):
        self.storage = storage_adapter
        self.redis = redis_client
        self.server_id = server_id or str(uuid.uuid4())
        self.use_distributed = redis_client is not None
        
        # Metrics for monitoring
        self.metrics = {
            'updates': 0,
            'conflicts': 0,
            'retries': 0,
            'redis_failures': 0
        }

    def update_revision(self, ref, max_retries: int = 5):
        """
        Update revision with automatic retry and conflict resolution.
        
        Args:
            ref: Reference object with revision attribute
            max_retries: Maximum number of retry attempts
        
        Returns:
            Updated RevisionList
        """
        self.metrics['updates'] += 1
        
        if self.use_distributed and self._is_redis_available():
            try:
                return self._update_with_redis_lock(ref)
            except Exception as e:
                # Fallback to file-based locking if Redis fails
                self.metrics['redis_failures'] += 1
                print(f"Redis lock failed, falling back to file lock: {e}")
                return self._update_with_file_lock(ref, max_retries)
        else:
            return self._update_with_file_lock(ref, max_retries)

    def _is_redis_available(self):
        """Check if Redis is available"""
        if not self.redis:
            return False
        try:
            self.redis.ping()
            return True
        except Exception:
            return False

    def _update_with_redis_lock(self, ref):
        """Use distributed Redis lock"""
        lock_key = f"revision_lock:{ref.name}/{ref.version}"
        lock_value = f"{self.server_id}:{uuid.uuid4().hex}"
        
        # Acquire distributed lock
        acquired = self.redis.set(lock_key, lock_value, nx=True, ex=10)
        if not acquired:
            raise TimeoutError("Could not acquire Redis lock")
        
        try:
            return self._perform_update(ref)
        finally:
            # Release lock
            lua_script = """
            if redis.call("get", KEYS[1]) == ARGV[1] then
                return redis.call("del", KEYS[1])
            end
            """
            self.redis.eval(lua_script, 1, lock_key, lock_value)

    def _update_with_file_lock(self, ref, max_retries: int):
        """Use local file lock with retry and exponential backoff"""
        rev_file_path = self._get_revision_file(ref)
        
        for attempt in range(max_retries):
            try:
                def update_func(old_contents):
                    if old_contents:
                        rev_list = VersionedRevisionList.loads(old_contents)
                        old_version = rev_list.get_version()
                    else:
                        rev_list = VersionedRevisionList()
                        old_version = 0

                    # Apply change
                    changed = rev_list.add_revision(ref.revision)
                    if not changed:
                        return None  # No update needed

                    new_contents = rev_list.dumps()
                    new_version = rev_list.get_version()

                    # Return both contents and metadata
                    return (new_contents, {
                        'old_version': old_version,
                        'new_version': new_version,
                        'revision_list': rev_list
                    })

                result = self.storage.atomic_update_file(
                    rev_file_path,
                    update_func,
                    lock_file=rev_file_path + ".lock",
                    timeout=10.0
                )

                if result:
                    return result['revision_list']
                else:
                    # No update needed, read and return current state
                    contents = self.storage.read_file(
                        rev_file_path, 
                        lock_file=rev_file_path + ".lock"
                    )
                    return VersionedRevisionList.loads(contents)

            except TimeoutError as e:
                self.metrics['conflicts'] += 1
                
                if attempt == max_retries - 1:
                    raise RuntimeError(f"Failed to update after {max_retries} attempts") from e

                # Exponential backoff with jitter
                self.metrics['retries'] += 1
                sleep_time = (2 ** attempt) * 0.1 + random.uniform(0, 0.1)
                time.sleep(sleep_time)

    def _perform_update(self, ref):
        """Perform the actual update operation"""
        rev_file_path = self._get_revision_file(ref)
        
        # Read current state
        if os.path.exists(rev_file_path):
            with open(rev_file_path, 'r') as f:
                rev_list = VersionedRevisionList.loads(f.read())
        else:
            rev_list = VersionedRevisionList()
        
        # Apply update
        changed = rev_list.add_revision(ref.revision)
        
        # Write if changed
        if changed:
            temp_path = rev_file_path + f".tmp.{uuid.uuid4().hex}"
            with open(temp_path, 'w') as f:
                f.write(rev_list.dumps())
            os.replace(temp_path, rev_file_path)
        
        return rev_list

    def _get_revision_file(self, ref):
        """Get path to revision file"""
        # This would use actual ServerStore logic
        raise NotImplementedError("Implement based on ServerStore")

    def get_metrics(self):
        """Get performance metrics"""
        total = max(1, self.metrics['updates'])
        return {
            'total_updates': self.metrics['updates'],
            'conflict_rate': self.metrics['conflicts'] / total,
            'retry_rate': self.metrics['retries'] / total,
            'redis_failure_rate': self.metrics['redis_failures'] / total
        }


# ============================================================================
# Usage Examples
# ============================================================================

def example_usage():
    """Demonstrate usage of different implementations"""
    
    # Example 1: Thread-safe single server
    print("=== Example 1: Thread-Safe RevisionList ===")
    rev_list = ThreadSafeRevisionList()
    rev_list.add_revision("rev1")
    rev_list.add_revision("rev2")
    print(f"Latest: {rev_list.latest_revision()}")
    print(f"All revisions: {rev_list.as_list()}")
    
    # Example 2: Versioned with conflict detection
    print("\n=== Example 2: Versioned RevisionList ===")
    versioned = VersionedRevisionList()
    versioned.add_revision("rev1")
    print(f"Version after first add: {versioned.get_version()}")
    versioned.add_revision("rev2")
    print(f"Version after second add: {versioned.get_version()}")
    
    # Example 3: CRDT for distributed systems
    print("\n=== Example 3: CRDT RevisionList ===")
    server1_list = CRDTRevisionList("server1")
    server2_list = CRDTRevisionList("server2")
    
    server1_list.add_revision("rev1", timestamp=100)
    server2_list.add_revision("rev2", timestamp=101)
    
    # Merge changes from both servers
    server1_list.merge(server2_list)
    server2_list.merge(server1_list)
    
    print(f"Server1 revisions: {server1_list.as_list()}")
    print(f"Server2 revisions: {server2_list.as_list()}")
    print("Both servers converged to same state!")


if __name__ == "__main__":
    example_usage()
