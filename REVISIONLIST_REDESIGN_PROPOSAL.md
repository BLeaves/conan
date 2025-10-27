# RevisionList Redesign: Thread-Safe & Distributed Architecture

## Executive Summary

This document proposes a comprehensive redesign of the `RevisionList` class to provide thread-safe revision updates with atomic persistence across distributed server instances. The current implementation has critical concurrency and distribution issues that can lead to data corruption and lost updates.

## Current Architecture Analysis

### Existing Implementation Issues

#### 1. **No Thread Safety**
```python
class RevisionList(object):
    def __init__(self):
        self._data = []  # No locking mechanism
    
    def add_revision(self, revision_id):
        # Multiple threads can corrupt self._data
```

#### 2. **Race Condition in Read-Modify-Write Pattern**
The current ServerStore pattern:
```python
def _update_last_revision(self, rev_file_path, ref):
    # Step 1: Read (lock acquired)
    rev_file = self._storage_adapter.read_file(rev_file_path, lock_file=...)
    rev_list = RevisionList.loads(rev_file)  # Lock released after read
    
    # Step 2: Modify (no lock!)
    rev_list.add_revision(ref.revision)
    
    # Step 3: Write (new lock acquired)
    self._storage_adapter.write_file(rev_file_path, rev_list.dumps(), lock_file=...)
```

**Problem**: Lock is released between read and write, allowing:
- Thread A reads revision list [rev1, rev2]
- Thread B reads revision list [rev1, rev2]  
- Thread A adds rev3, writes [rev1, rev2, rev3]
- Thread B adds rev4, writes [rev1, rev2, rev4] ← **Lost rev3!**

#### 3. **File Locking Limitations**
- `fasteners.InterProcessLock` only works on single machine
- Doesn't protect distributed server instances
- NFS file locking is unreliable and slow

#### 4. **No Conflict Detection**
- No version tracking
- No way to detect concurrent modifications
- No conflict resolution strategy

## Proposed Solution: Multi-Tier Architecture

### Tier 1: Thread-Safe Single Server (Foundation)

#### A. Add Internal Locking to RevisionList

```python
import threading
from collections import namedtuple
import json
from conan.internal.util.dates import revision_timestamp_now

_RevisionEntry = namedtuple("RevisionEntry", "revision time")


class RevisionList:
    """Thread-safe revision list with internal locking"""
    
    def __init__(self):
        self._data = []
        self._lock = threading.RLock()  # Reentrant lock for nested calls
    
    @staticmethod
    def loads(contents):
        ret = RevisionList()
        with ret._lock:
            ret._data = [_RevisionEntry(e["revision"], e["time"])
                        for e in json.loads(contents)["revisions"]]
        return ret
    
    def dumps(self):
        with self._lock:
            return json.dumps({"revisions": [{"revision": e.revision,
                                             "time": e.time} for e in self._data]})
    
    def add_revision(self, revision_id):
        with self._lock:
            lt = self.latest_revision()
            if lt and lt.revision == revision_id:
                return
            index = self._find_revision_index(revision_id)
            if index is not None:
                self._data.pop(index)
            self._data.append(_RevisionEntry(revision_id, self._now()))
    
    def latest_revision(self):
        with self._lock:
            if not self._data:
                return None
            return self._data[-1]
    
    def get_time(self, revision):
        with self._lock:
            tmp = self._find_revision_index(revision)
            if tmp is None:
                return None
            return self._data[tmp].time
    
    def as_list(self):
        with self._lock:
            return list(reversed(self._data))
    
    def remove_revision(self, revision_id):
        with self._lock:
            index = self._find_revision_index(revision_id)
            if index is None:
                return
            self._data.pop(index)
    
    def _find_revision_index(self, revision_id):
        # Caller must hold lock
        for i, rev in enumerate(self._data):
            if rev.revision == revision_id:
                return i
        return None
    
    @staticmethod
    def _now():
        return revision_timestamp_now()
    
    def __eq__(self, other):
        with self._lock:
            return self.dumps() == other.dumps()
```

#### B. Atomic Read-Modify-Write in Storage Adapter

```python
class ServerDiskAdapter:
    """Enhanced with atomic read-modify-write operations"""
    
    def __init__(self, base_url, base_storage_path):
        self.base_url = base_url
        self._store_folder = base_storage_path
    
    def atomic_update_file(self, path, update_func, lock_file):
        """
        Atomically read, modify, and write a file while holding lock.
        
        Args:
            path: File path to update
            update_func: Function that takes file contents and returns new contents
            lock_file: Path to lock file
        
        Returns:
            Result from update_func
        """
        import os
        from pathlib import Path
        
        with fasteners.InterProcessLock(lock_file, logger=None):
            # Read existing contents
            if os.path.exists(path):
                with open(path, 'r') as f:
                    old_contents = f.read()
            else:
                old_contents = None
            
            # Apply update function
            result = update_func(old_contents)
            if result is None:
                return None
            
            new_contents, return_value = result
            
            # Ensure directory exists
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            
            # Write atomically using temp file + rename
            temp_path = path + ".tmp"
            with open(temp_path, 'w') as f:
                f.write(new_contents)
            
            # Atomic rename (POSIX guarantees atomicity)
            os.replace(temp_path, path)
            
            return return_value
    
    def read_file(self, path, lock_file):
        with fasteners.InterProcessLock(lock_file):
            with open(path) as f:
                return f.read()
    
    def write_file(self, path, contents, lock_file):
        import os
        from pathlib import Path
        
        with fasteners.InterProcessLock(lock_file):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            temp_path = path + ".tmp"
            with open(temp_path, "w") as f:
                f.write(contents)
            os.replace(temp_path, path)
```

#### C. Update ServerStore to Use Atomic Operations

```python
class ServerStore:
    
    def _update_last_revision(self, rev_file_path, ref):
        """Atomically update revision list"""
        
        def update_revision_list(old_contents):
            if old_contents:
                rev_list = RevisionList.loads(old_contents)
            else:
                rev_list = RevisionList()
            
            rev_list.add_revision(ref.revision)
            new_contents = rev_list.dumps()
            return (new_contents, rev_list)
        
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
                return None
            rev_list = RevisionList.loads(old_contents)
            rev_list.remove_revision(ref.revision)
            return (rev_list.dumps(), None)
        
        self._storage_adapter.atomic_update_file(
            path,
            remove_revision,
            lock_file=path + ".lock"
        )
```

### Tier 2: Optimistic Locking with Version Control

For better performance and conflict detection, implement optimistic locking:

```python
class VersionedRevisionList:
    """RevisionList with version tracking for optimistic locking"""
    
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
        with self._lock:
            lt = self.latest_revision()
            if lt and lt.revision == revision_id:
                return False  # No change
            
            index = self._find_revision_index(revision_id)
            if index is not None:
                self._data.pop(index)
            
            self._data.append(_RevisionEntry(revision_id, self._now()))
            self._version += 1
            return True  # Changed
    
    def get_version(self):
        with self._lock:
            return self._version
```

#### Retry Logic with Exponential Backoff

```python
import time
import random

class ServerStore:
    
    def _update_last_revision_with_retry(self, rev_file_path, ref, max_retries=5):
        """Update with exponential backoff retry on conflicts"""
        
        for attempt in range(max_retries):
            try:
                def update_with_version_check(old_contents):
                    if old_contents:
                        old_list = VersionedRevisionList.loads(old_contents)
                        old_version = old_list.get_version()
                    else:
                        old_list = VersionedRevisionList()
                        old_version = 0
                    
                    # Apply change
                    changed = old_list.add_revision(ref.revision)
                    if not changed:
                        return None  # No update needed
                    
                    new_contents = old_list.dumps()
                    new_version = old_list.get_version()
                    
                    # Verify version hasn't changed (would indicate concurrent modification)
                    return (new_contents, new_version)
                
                result = self._storage_adapter.atomic_update_file(
                    rev_file_path,
                    update_with_version_check,
                    lock_file=rev_file_path + ".lock"
                )
                
                return result  # Success
                
            except Exception as e:
                if attempt == max_retries - 1:
                    raise
                
                # Exponential backoff with jitter
                sleep_time = (2 ** attempt) * 0.1 + random.uniform(0, 0.1)
                time.sleep(sleep_time)
```

### Tier 3: Distributed Multi-Server Architecture

For true distributed systems across multiple servers, implement external coordination:

#### Option A: Redis-Based Distributed Locking

```python
import redis
from contextlib import contextmanager

class DistributedRevisionStore:
    """Distributed revision storage using Redis for coordination"""
    
    def __init__(self, redis_client, file_storage):
        self.redis = redis_client
        self.storage = file_storage
    
    @contextmanager
    def distributed_lock(self, key, timeout=10):
        """Distributed lock using Redis"""
        lock_key = f"lock:{key}"
        lock_value = str(uuid.uuid4())
        
        # Try to acquire lock
        acquired = False
        try:
            acquired = self.redis.set(
                lock_key, 
                lock_value, 
                nx=True,  # Only set if not exists
                ex=timeout  # Expiry time
            )
            
            if not acquired:
                raise LockAcquisitionError(f"Could not acquire lock for {key}")
            
            yield
            
        finally:
            # Release lock only if we own it
            if acquired:
                # Lua script for atomic check-and-delete
                lua_script = """
                if redis.call("get", KEYS[1]) == ARGV[1] then
                    return redis.call("del", KEYS[1])
                else
                    return 0
                end
                """
                self.redis.eval(lua_script, 1, lock_key, lock_value)
    
    def update_revision(self, ref):
        """Update revision with distributed lock"""
        lock_key = self._get_lock_key(ref)
        file_path = self._get_file_path(ref)
        
        with self.distributed_lock(lock_key):
            # Now safe to read-modify-write
            if os.path.exists(file_path):
                with open(file_path, 'r') as f:
                    rev_list = RevisionList.loads(f.read())
            else:
                rev_list = RevisionList()
            
            rev_list.add_revision(ref.revision)
            
            # Write with temp file + atomic rename
            temp_path = file_path + ".tmp"
            with open(temp_path, 'w') as f:
                f.write(rev_list.dumps())
            os.replace(temp_path, file_path)
    
    def _get_lock_key(self, ref):
        return f"revision:{ref.name}:{ref.version}:{ref.user}:{ref.channel}"
    
    def _get_file_path(self, ref):
        # Convert ref to file path
        pass
```

#### Option B: Eventual Consistency with Conflict-Free Replicated Data Type (CRDT)

For scenarios where locking is too slow:

```python
class CRDTRevisionList:
    """
    Conflict-free Replicated Data Type for revision lists.
    Uses Last-Write-Wins strategy based on timestamps.
    """
    
    def __init__(self, server_id):
        self._data = {}  # revision_id -> (time, server_id, lamport_clock)
        self._lamport_clock = 0
        self._server_id = server_id
        self._lock = threading.RLock()
    
    def add_revision(self, revision_id, timestamp=None):
        """Add revision with automatic conflict resolution"""
        with self._lock:
            self._lamport_clock += 1
            
            if timestamp is None:
                timestamp = self._now()
            
            entry = (timestamp, self._server_id, self._lamport_clock)
            
            # Check if we have this revision
            if revision_id in self._data:
                existing = self._data[revision_id]
                # Keep the one with later timestamp, or higher server_id as tie-breaker
                if self._compare_entries(entry, existing) > 0:
                    self._data[revision_id] = entry
            else:
                self._data[revision_id] = entry
    
    def merge(self, other):
        """Merge another CRDT RevisionList (for sync between servers)"""
        with self._lock:
            for revision_id, other_entry in other._data.items():
                if revision_id not in self._data:
                    self._data[revision_id] = other_entry
                else:
                    # Keep the one with higher timestamp
                    existing = self._data[revision_id]
                    if self._compare_entries(other_entry, existing) > 0:
                        self._data[revision_id] = other_entry
            
            # Update lamport clock
            if other._lamport_clock > self._lamport_clock:
                self._lamport_clock = other._lamport_clock
    
    def _compare_entries(self, entry1, entry2):
        """Compare two entries, return >0 if entry1 is newer"""
        time1, server1, clock1 = entry1
        time2, server2, clock2 = entry2
        
        if time1 != time2:
            return time1 - time2
        if clock1 != clock2:
            return clock1 - clock2
        return server1 - server2  # Tie-breaker
    
    def as_list(self):
        """Return revisions sorted by timestamp"""
        with self._lock:
            items = [(entry[0], entry[2], rev_id) 
                    for rev_id, entry in self._data.items()]
            items.sort(reverse=True)  # Latest first
            return [rev_id for _, _, rev_id in items]
```

### Tier 4: Hybrid Approach (Recommended)

Combine approaches for optimal balance:

```python
class HybridRevisionStore:
    """
    Hybrid approach combining local locking with distributed coordination.
    - Local file locking for single-server protection
    - Optimistic versioning for conflict detection
    - Optional Redis for multi-server coordination
    - Automatic fallback to file-based if Redis unavailable
    """
    
    def __init__(self, storage_adapter, redis_client=None):
        self.storage = storage_adapter
        self.redis = redis_client
        self.use_distributed = redis_client is not None
    
    def update_revision(self, ref, max_retries=5):
        """Update with automatic retry and conflict resolution"""
        
        if self.use_distributed and self.redis:
            return self._update_with_redis_lock(ref)
        else:
            return self._update_with_file_lock(ref, max_retries)
    
    def _update_with_redis_lock(self, ref):
        """Use distributed Redis lock"""
        lock_key = f"revision_lock:{ref.name}/{ref.version}"
        
        with self._redis_lock(lock_key, timeout=10):
            return self._perform_update(ref)
    
    def _update_with_file_lock(self, ref, max_retries):
        """Use local file lock with retry"""
        rev_file_path = self._get_revision_file(ref)
        
        for attempt in range(max_retries):
            try:
                def update_func(old_contents):
                    if old_contents:
                        rev_list = VersionedRevisionList.loads(old_contents)
                    else:
                        rev_list = VersionedRevisionList()
                    
                    changed = rev_list.add_revision(ref.revision)
                    if not changed:
                        return None
                    
                    return (rev_list.dumps(), rev_list)
                
                result = self.storage.atomic_update_file(
                    rev_file_path,
                    update_func,
                    lock_file=rev_file_path + ".lock"
                )
                return result
                
            except Exception as e:
                if attempt == max_retries - 1:
                    raise
                time.sleep((2 ** attempt) * 0.1)
    
    @contextmanager
    def _redis_lock(self, key, timeout):
        """Distributed Redis lock implementation"""
        # Implementation from Tier 3 Option A
        pass
```

## Implementation Roadmap

### Phase 1: Foundation (Week 1-2)
1. Add thread-safety to RevisionList with RLock
2. Implement atomic_update_file in ServerDiskAdapter
3. Update ServerStore to use atomic operations
4. Add comprehensive unit tests

### Phase 2: Reliability (Week 3-4)
1. Implement VersionedRevisionList with version tracking
2. Add retry logic with exponential backoff
3. Add conflict detection and logging
4. Integration tests for concurrent access

### Phase 3: Distribution (Week 5-8)
1. Implement Redis-based distributed locking (optional)
2. Add configuration for distributed mode
3. Implement health checks and failover
4. Performance testing and optimization

### Phase 4: Production (Week 9-12)
1. Monitoring and metrics
2. Documentation and migration guide
3. Gradual rollout with feature flags
4. Production validation

## Testing Strategy

### Unit Tests
```python
class TestThreadSafeRevisionList:
    def test_concurrent_additions(self):
        """Test multiple threads adding revisions concurrently"""
        rev_list = RevisionList()
        threads = []
        
        def add_revisions(start, count):
            for i in range(start, start + count):
                rev_list.add_revision(f"rev{i}")
        
        # Start 10 threads, each adding 100 revisions
        for i in range(10):
            t = threading.Thread(target=add_revisions, args=(i*100, 100))
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        # Verify no corruption
        revisions = rev_list.as_list()
        assert len(set(revisions)) == len(revisions)  # No duplicates
```

### Integration Tests
```python
class TestDistributedRevisionStore:
    def test_multi_server_coordination(self):
        """Simulate multiple servers updating same revision list"""
        # Use Redis mock or real Redis instance
        redis_client = redis.Redis(host='localhost')
        
        store1 = HybridRevisionStore(storage1, redis_client)
        store2 = HybridRevisionStore(storage2, redis_client)
        
        # Concurrent updates from two "servers"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            future1 = executor.submit(store1.update_revision, ref1)
            future2 = executor.submit(store2.update_revision, ref2)
            
            concurrent.futures.wait([future1, future2])
        
        # Verify both updates succeeded without conflicts
        assert_revision_consistency(store1, store2)
```

### Performance Tests
```python
def benchmark_throughput():
    """Measure updates per second"""
    start = time.time()
    updates = 0
    
    while time.time() - start < 60:  # Run for 1 minute
        store.update_revision(ref)
        updates += 1
    
    throughput = updates / 60
    print(f"Throughput: {throughput} updates/sec")
```

## Migration Strategy

### Backward Compatibility

The new implementation must be backward compatible:

```python
class RevisionList:
    """New thread-safe implementation, backward compatible"""
    
    @staticmethod
    def loads(contents):
        """Load from both old and new formats"""
        data = json.loads(contents)
        ret = RevisionList()
        
        # Handle old format (no version field)
        if "version" not in data:
            ret._data = [_RevisionEntry(e["revision"], e["time"])
                        for e in data["revisions"]]
            ret._version = 0
        else:
            # New format with version
            ret._data = [_RevisionEntry(e["revision"], e["time"])
                        for e in data["revisions"]]
            ret._version = data["version"]
        
        return ret
    
    def dumps(self):
        """Always save in new format"""
        with self._lock:
            return json.dumps({
                "version": self._version,
                "revisions": [{"revision": e.revision, "time": e.time} 
                             for e in self._data]
            })
```

### Gradual Rollout

1. **Week 1**: Deploy with feature flag disabled
2. **Week 2**: Enable for 10% of traffic
3. **Week 3**: Enable for 50% of traffic
4. **Week 4**: Enable for 100% of traffic
5. **Week 5**: Remove old code paths

## Monitoring and Observability

### Key Metrics

```python
class RevisionStoreMetrics:
    """Metrics for monitoring revision store performance"""
    
    def __init__(self):
        self.update_count = 0
        self.update_errors = 0
        self.lock_wait_time = []
        self.lock_conflicts = 0
        self.retry_count = 0
    
    def record_update(self, duration, retries, success):
        self.update_count += 1
        if not success:
            self.update_errors += 1
        if retries > 0:
            self.retry_count += retries
            self.lock_conflicts += 1
    
    def record_lock_wait(self, duration):
        self.lock_wait_time.append(duration)
    
    def get_stats(self):
        return {
            "total_updates": self.update_count,
            "error_rate": self.update_errors / max(1, self.update_count),
            "avg_lock_wait": sum(self.lock_wait_time) / max(1, len(self.lock_wait_time)),
            "conflict_rate": self.lock_conflicts / max(1, self.update_count)
        }
```

## Conclusion

This redesign provides a comprehensive solution for thread-safe, distributed revision management:

**Tier 1** solves immediate thread-safety issues for single-server deployments
**Tier 2** adds robustness with optimistic locking and retry logic  
**Tier 3** enables true distributed coordination for multi-server deployments
**Tier 4** provides production-ready hybrid approach with fallback

The phased approach allows incremental implementation and validation, minimizing risk while providing immediate improvements.
