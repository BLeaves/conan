# RevisionList Migration Guide

## Overview

This guide provides step-by-step instructions for migrating from the current `RevisionList` implementation to the new thread-safe and distributed-ready versions.

## Table of Contents

1. [Current Architecture Issues](#current-architecture-issues)
2. [Migration Phases](#migration-phases)
3. [Phase 1: Basic Thread Safety](#phase-1-basic-thread-safety)
4. [Phase 2: Atomic Operations](#phase-2-atomic-operations)
5. [Phase 3: Distributed Coordination](#phase-3-distributed-coordination)
6. [Testing Strategy](#testing-strategy)
7. [Rollback Plan](#rollback-plan)
8. [Monitoring](#monitoring)

## Current Architecture Issues

### Problem 1: Race Condition in Read-Modify-Write

**Current Code:**
```python
def _update_last_revision(self, rev_file_path, ref):
    # Lock acquired
    if self._storage_adapter.path_exists(rev_file_path):
        rev_file = self._storage_adapter.read_file(rev_file_path,
                                                   lock_file=rev_file_path + ".lock")
        rev_list = RevisionList.loads(rev_file)
    # Lock released here!
    else:
        rev_list = RevisionList()
    
    # No lock held during modification
    rev_list.add_revision(ref.revision)
    
    # New lock acquired
    self._storage_adapter.write_file(rev_file_path, rev_list.dumps(),
                                     lock_file=rev_file_path + ".lock")
    # Lock released
```

**Timeline of Race Condition:**
```
T0: Thread A reads file [rev1, rev2]                  (lock acquired & released)
T1: Thread B reads file [rev1, rev2]                  (lock acquired & released)
T2: Thread A adds rev3 -> [rev1, rev2, rev3]          (no lock)
T3: Thread B adds rev4 -> [rev1, rev2, rev4]          (no lock)
T4: Thread A writes [rev1, rev2, rev3]                (lock acquired & released)
T5: Thread B writes [rev1, rev2, rev4]                (lock acquired & released)
Result: rev3 is LOST!
```

### Problem 2: No Internal Thread Safety

```python
class RevisionList(object):
    def __init__(self):
        self._data = []  # Mutable list with no locking
    
    def add_revision(self, revision_id):
        # Multiple threads can corrupt self._data
        index = self._find_revision_index(revision_id)
        if index:
            self._data.pop(index)  # Not atomic!
        self._data.append(...)     # Not atomic!
```

### Problem 3: Not Distributed-Safe

File locks (`fasteners.InterProcessLock`) only work on a single machine. Multiple servers accessing the same storage (e.g., NFS, shared S3) have no coordination.

## Migration Phases

### Phase 1: Basic Thread Safety (Week 1-2)

**Goal:** Make RevisionList thread-safe for single-server multi-threaded access.

#### Step 1.1: Update RevisionList Class

Replace `/workspace/conans/server/revision_list.py`:

```python
import json
import threading
from collections import namedtuple
from conan.internal.util.dates import revision_timestamp_now

_RevisionEntry = namedtuple("RevisionEntry", "revision time")


class RevisionList(object):
    """Thread-safe revision list with internal locking"""

    def __init__(self):
        self._data = []
        self._lock = threading.RLock()  # NEW: Reentrant lock

    @staticmethod
    def loads(contents):
        ret = RevisionList()
        with ret._lock:  # NEW: Lock during initialization
            ret._data = [_RevisionEntry(e["revision"], e["time"])
                        for e in json.loads(contents)["revisions"]]
        return ret

    def dumps(self):
        with self._lock:  # NEW: Lock during serialization
            return json.dumps({"revisions": [{"revision": e.revision,
                                             "time": e.time} for e in self._data]})

    def add_revision(self, revision_id):
        with self._lock:  # NEW: Lock entire operation
            lt = self.latest_revision()
            if lt and lt.revision == revision_id:
                return
            index = self._find_revision_index(revision_id)
            if index:
                self._data.pop(index)
            self._data.append(_RevisionEntry(revision_id, self._now()))

    @staticmethod
    def _now():
        return revision_timestamp_now()

    def latest_revision(self):
        with self._lock:  # NEW: Lock during read
            if not self._data:
                return None
            return self._data[-1]

    def get_time(self, revision):
        with self._lock:  # NEW: Lock during read
            tmp = self._find_revision_index(revision)
            if tmp is None:
                return None
            return self._data[tmp].time

    def as_list(self):
        with self._lock:  # NEW: Lock during read
            return list(reversed(self._data))

    def remove_revision(self, revision_id):
        with self._lock:  # NEW: Lock entire operation
            index = self._find_revision_index(revision_id)
            if index is None:
                return
            self._data.pop(index)

    def _find_revision_index(self, revision_id):
        # NOTE: Caller must hold lock
        for i, rev in enumerate(self._data):
            if rev.revision == revision_id:
                return i
        return None

    def __eq__(self, other):
        with self._lock:  # NEW: Lock during comparison
            return self.dumps() == other.dumps()
```

#### Step 1.2: Test Changes

Run existing tests to ensure backward compatibility:

```bash
# Run unit tests
pytest test/unittests/server/revision_list_test.py -v

# Run integration tests
pytest test/functional/revisions_test.py -v
```

#### Step 1.3: Add New Thread Safety Tests

Add to `test/unittests/server/revision_list_test.py`:

```python
import threading
from concurrent.futures import ThreadPoolExecutor

class TestRevisionListThreadSafety:
    """Test thread safety of RevisionList"""
    
    def test_concurrent_add_revisions(self):
        """Test multiple threads adding revisions concurrently"""
        rev_list = RevisionList()
        
        def add_revisions(start_id, count):
            for i in range(count):
                rev_list.add_revision(f"rev{start_id}_{i}")
        
        # 10 threads, 100 revisions each
        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(add_revisions, i, 100) for i in range(10)]
            for f in futures:
                f.result()
        
        revisions = rev_list.as_list()
        assert len(revisions) == 1000
        
        # Check all unique
        revision_ids = [r.revision for r in revisions]
        assert len(set(revision_ids)) == 1000
    
    def test_concurrent_read_write(self):
        """Test concurrent reads and writes"""
        rev_list = RevisionList()
        errors = []
        
        def writer():
            try:
                for i in range(50):
                    rev_list.add_revision(f"rev{i}")
            except Exception as e:
                errors.append(e)
        
        def reader():
            try:
                for _ in range(100):
                    rev_list.latest_revision()
                    rev_list.as_list()
            except Exception as e:
                errors.append(e)
        
        threads = []
        for _ in range(5):
            threads.append(threading.Thread(target=writer))
        for _ in range(10):
            threads.append(threading.Thread(target=reader))
        
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        
        assert len(errors) == 0
```

### Phase 2: Atomic Operations (Week 3-4)

**Goal:** Eliminate race condition in ServerStore's read-modify-write cycle.

#### Step 2.1: Update ServerDiskAdapter

Add atomic update method to `/workspace/conans/server/store/disk_adapter.py`:

```python
import os
import uuid
import fasteners
from pathlib import Path
from conan.internal.errors import NotFoundException
from conan.internal.util.files import rmdir
from conans.server.utils.files import path_exists, relative_dirs


class ServerDiskAdapter:
    """Manage access to disk files with common methods required for conan operations"""
    
    def __init__(self, base_url, base_storage_path):
        self.base_url = base_url
        self._store_folder = base_storage_path

    def atomic_update_file(self, path, update_func, lock_file, timeout=30.0):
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
                    # Sync to disk for durability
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

    # Keep existing methods...
    def get_file_list(self, absolute_path=""):
        if not path_exists(absolute_path, self._store_folder):
            raise NotFoundException("")
        paths = relative_dirs(absolute_path)
        abs_paths = [os.path.join(absolute_path, relpath) for relpath in paths]
        return abs_paths

    def delete_folder(self, path):
        if not path_exists(path, self._store_folder):
            raise NotFoundException("")
        rmdir(path)

    def path_exists(self, path):
        return os.path.exists(path)

    def read_file(self, path, lock_file):
        with fasteners.InterProcessLock(lock_file):
            with open(path) as f:
                return f.read()

    def write_file(self, path, contents, lock_file):
        """Write file with atomic rename"""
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
```

#### Step 2.2: Update ServerStore

Update `/workspace/conans/server/store/server_store.py` to use atomic operations:

```python
def _update_last_revision(self, rev_file_path, ref):
    """Atomically update revision list"""
    
    def update_revision_list(old_contents):
        """
        Update function called while holding lock.
        
        Args:
            old_contents: Current file contents or None
        
        Returns:
            Tuple of (new_contents, return_value) or None for no-op
        """
        if old_contents:
            rev_list = RevisionList.loads(old_contents)
        else:
            rev_list = RevisionList()
        
        # Add revision
        assert ref.revision is not None, "Invalid revision for: %s" % repr(ref)
        rev_list.add_revision(ref.revision)
        
        new_contents = rev_list.dumps()
        return (new_contents, rev_list)
    
    # Atomic read-modify-write while holding lock
    self._storage_adapter.atomic_update_file(
        rev_file_path,
        update_revision_list,
        lock_file=rev_file_path + ".lock"
    )


def _remove_revision_from_index(self, ref):
    """Atomically remove revision from index"""
    path = self._recipe_revisions_file(ref)
    
    def remove_revision(old_contents):
        if not old_contents:
            return None  # Nothing to remove
        
        rev_list = RevisionList.loads(old_contents)
        rev_list.remove_revision(ref.revision)
        return (rev_list.dumps(), None)
    
    self._storage_adapter.atomic_update_file(
        path,
        remove_revision,
        lock_file=path + ".lock"
    )


def _remove_package_revision_from_index(self, pref):
    """Atomically remove package revision from index"""
    path = self._package_revisions_file(pref)
    
    def remove_revision(old_contents):
        if not old_contents:
            return None
        
        rev_list = RevisionList.loads(old_contents)
        rev_list.remove_revision(pref.revision)
        return (rev_list.dumps(), None)
    
    self._storage_adapter.atomic_update_file(
        path,
        remove_revision,
        lock_file=path + ".lock"
    )
```

#### Step 2.3: Integration Testing

Add tests to verify atomic behavior:

```python
class TestAtomicServerStore:
    """Test atomic operations in ServerStore"""
    
    def test_concurrent_revision_updates(self):
        """Test multiple threads updating same revision list"""
        # Setup server store
        store = ServerStore(storage_adapter)
        
        # Create reference
        ref = RecipeReference.loads("pkg/1.0@user/channel")
        
        # Update from multiple threads
        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = []
            for i in range(100):
                new_ref = ref.copy_with_revs(f"rev{i}")
                futures.append(executor.submit(store.update_last_revision, new_ref))
            
            for f in futures:
                f.result()
        
        # Verify all revisions present
        revisions = store.get_recipe_revisions_references(ref.copy_clear_revs())
        assert len(revisions) == 100
```

### Phase 3: Distributed Coordination (Week 5-8)

**Goal:** Enable multi-server deployments with Redis coordination.

#### Step 3.1: Add Configuration

Add to server configuration:

```python
# conans/server/conf/default_server.conf
[storage]
# ... existing config ...

[coordination]
# Optional: Redis for distributed coordination
# If not set, falls back to file-based locking
redis_host=localhost
redis_port=6379
redis_db=0
redis_password=
# Server instance ID (auto-generated if not set)
server_id=
```

#### Step 3.2: Implement Redis Coordinator

Create new file `/workspace/conans/server/coordination.py`:

```python
"""
Distributed coordination for multi-server deployments.
"""
import uuid
import time
from contextlib import contextmanager


class DistributedCoordinator:
    """Coordinates access across distributed server instances"""
    
    def __init__(self, redis_client=None, server_id=None):
        self.redis = redis_client
        self.server_id = server_id or str(uuid.uuid4())
    
    @contextmanager
    def lock(self, key, timeout=10):
        """
        Acquire distributed lock.
        Falls back to no-op if Redis unavailable.
        """
        if not self.redis:
            # No Redis, yield immediately (rely on file locking)
            yield
            return
        
        lock_key = f"conan:lock:{key}"
        lock_value = f"{self.server_id}:{uuid.uuid4().hex}"
        acquired = False
        
        try:
            # Try to acquire
            end_time = time.time() + timeout
            while time.time() < end_time:
                acquired = self.redis.set(
                    lock_key, lock_value, nx=True, ex=timeout
                )
                if acquired:
                    break
                time.sleep(0.01)
            
            if not acquired:
                raise TimeoutError(f"Could not acquire distributed lock: {key}")
            
            yield
        
        finally:
            if acquired:
                # Release atomically
                lua_script = """
                if redis.call("get", KEYS[1]) == ARGV[1] then
                    return redis.call("del", KEYS[1])
                end
                """
                self.redis.eval(lua_script, 1, lock_key, lock_value)


class HybridCoordinator:
    """Combines file locking with optional Redis coordination"""
    
    def __init__(self, storage_adapter, redis_client=None, server_id=None):
        self.storage = storage_adapter
        self.dist_coordinator = DistributedCoordinator(redis_client, server_id)
    
    def update_revision(self, ref):
        """Update with dual locking: Redis + file"""
        rev_file_path = self._get_revision_file(ref)
        lock_key = self._get_lock_key(ref)
        
        # Outer lock: distributed (optional)
        with self.dist_coordinator.lock(lock_key):
            # Inner lock: file-based (always)
            def update_func(old_contents):
                if old_contents:
                    rev_list = RevisionList.loads(old_contents)
                else:
                    rev_list = RevisionList()
                
                rev_list.add_revision(ref.revision)
                return (rev_list.dumps(), rev_list)
            
            return self.storage.atomic_update_file(
                rev_file_path,
                update_func,
                lock_file=rev_file_path + ".lock"
            )
    
    def _get_lock_key(self, ref):
        return f"revision:{ref.name}:{ref.version}:{ref.user}:{ref.channel}"
    
    def _get_revision_file(self, ref):
        # Use ServerStore logic
        pass
```

#### Step 3.3: Update ServerStore

Integrate coordination into ServerStore:

```python
class ServerStore(object):

    def __init__(self, storage_adapter, coordinator=None):
        self._storage_adapter = storage_adapter
        self._store_folder = storage_adapter._store_folder
        self._coordinator = coordinator  # Optional

    def _update_last_revision(self, rev_file_path, ref):
        """Update with optional distributed coordination"""
        
        if self._coordinator:
            # Use coordinator for distributed deployments
            return self._coordinator.update_revision(ref)
        else:
            # Use simple atomic update for single-server
            def update_func(old_contents):
                if old_contents:
                    rev_list = RevisionList.loads(old_contents)
                else:
                    rev_list = RevisionList()
                
                rev_list.add_revision(ref.revision)
                return (rev_list.dumps(), rev_list)
            
            return self._storage_adapter.atomic_update_file(
                rev_file_path,
                update_func,
                lock_file=rev_file_path + ".lock"
            )
```

## Testing Strategy

### Unit Tests

```bash
# Test thread safety
pytest test/unittests/server/revision_list_test.py::TestRevisionListThreadSafety -v

# Test atomic operations
pytest test/unittests/server/test_atomic_operations.py -v
```

### Integration Tests

```bash
# Test with file backend
pytest test/integration/server/test_concurrent_access.py -v

# Test with Redis (requires Redis running)
REDIS_HOST=localhost pytest test/integration/server/test_distributed_coordination.py -v
```

### Load Tests

```python
# test/performance/test_revision_list_load.py
import time
from concurrent.futures import ThreadPoolExecutor

def test_throughput():
    """Measure revision updates per second"""
    store = ServerStore(storage_adapter)
    
    start = time.time()
    count = 0
    
    with ThreadPoolExecutor(max_workers=50) as executor:
        for i in range(1000):
            ref = RecipeReference.loads(f"pkg{i}/1.0@user/channel#rev{i}")
            executor.submit(store.update_last_revision, ref)
            count += 1
    
    duration = time.time() - start
    throughput = count / duration
    
    print(f"Throughput: {throughput:.1f} updates/sec")
    assert throughput > 100  # Should handle at least 100/sec
```

## Rollback Plan

### Feature Flag

Implement feature flag to toggle new behavior:

```python
# In ServerStore
USE_ATOMIC_UPDATES = os.environ.get('CONAN_ATOMIC_UPDATES', 'true').lower() == 'true'

def _update_last_revision(self, rev_file_path, ref):
    if USE_ATOMIC_UPDATES:
        return self._update_last_revision_atomic(rev_file_path, ref)
    else:
        return self._update_last_revision_legacy(rev_file_path, ref)
```

### Rollback Steps

1. Set environment variable: `CONAN_ATOMIC_UPDATES=false`
2. Restart servers
3. Monitor for issues
4. If stable, remove old code paths

## Monitoring

### Metrics to Track

```python
class RevisionStoreMetrics:
    """Track revision store performance"""
    
    def __init__(self):
        self.update_count = 0
        self.update_errors = 0
        self.lock_timeouts = 0
        self.lock_wait_times = []
    
    def record_update(self, duration, success, lock_wait_time):
        self.update_count += 1
        if not success:
            self.update_errors += 1
        if lock_wait_time:
            self.lock_wait_times.append(lock_wait_time)
    
    def record_timeout(self):
        self.lock_timeouts += 1
    
    def get_stats(self):
        return {
            'total_updates': self.update_count,
            'error_rate': self.update_errors / max(1, self.update_count),
            'timeout_rate': self.lock_timeouts / max(1, self.update_count),
            'avg_lock_wait': sum(self.lock_wait_times) / max(1, len(self.lock_wait_times))
        }
```

### Logging

Add structured logging:

```python
import logging

logger = logging.getLogger("conan.server.revisions")

def _update_last_revision(self, rev_file_path, ref):
    start = time.time()
    try:
        # ... update logic ...
        logger.info(
            "Revision updated",
            extra={
                'ref': str(ref),
                'duration_ms': (time.time() - start) * 1000,
                'success': True
            }
        )
    except Exception as e:
        logger.error(
            "Revision update failed",
            extra={
                'ref': str(ref),
                'duration_ms': (time.time() - start) * 1000,
                'error': str(e)
            }
        )
        raise
```

## Deployment Checklist

- [ ] Phase 1: Thread safety implemented and tested
- [ ] Phase 2: Atomic operations implemented and tested  
- [ ] Phase 3: Distributed coordination implemented (if needed)
- [ ] Unit tests pass
- [ ] Integration tests pass
- [ ] Load tests meet performance targets
- [ ] Feature flag implemented
- [ ] Monitoring in place
- [ ] Rollback plan documented
- [ ] Team trained on new architecture
- [ ] Deployment to staging environment
- [ ] Smoke tests in staging
- [ ] Gradual rollout to production (10%, 50%, 100%)
- [ ] Monitor metrics for 48 hours
- [ ] Remove old code paths
- [ ] Update documentation

## Conclusion

This migration provides:

- ✅ Thread safety for multi-threaded servers
- ✅ Atomic operations preventing data loss
- ✅ Optional distributed coordination for multi-server
- ✅ Backward compatibility
- ✅ Graceful degradation (Redis optional)
- ✅ Comprehensive testing
- ✅ Safe rollback path

The phased approach allows validation at each step while maintaining production stability.
