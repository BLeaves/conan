# RevisionList Architecture Summary

## Quick Reference

### Current vs. Proposed Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                   CURRENT ARCHITECTURE                       │
├─────────────────────────────────────────────────────────────┤
│                                                              │
│  ┌────────┐      ┌────────┐      ┌────────┐                │
│  │Thread A│      │Thread B│      │Thread C│                │
│  └───┬────┘      └───┬────┘      └───┬────┘                │
│      │               │               │                      │
│      ├───read────────┤───read────────┤───read────────       │
│      │  [rev1,rev2]  │  [rev1,rev2]  │  [rev1,rev2]        │
│      │               │               │                      │
│      │  +rev3        │  +rev4        │  +rev5              │
│      │               │               │                      │
│      ├───write───────┤───write───────┤───write──────        │
│      │  [r1,r2,r3]   │  [r1,r2,r4]   │  [r1,r2,r5]         │
│      │               │               │                      │
│      v               v               v                      │
│   ❌ RESULT: Lost updates! Only one revision survives      │
│                                                              │
└─────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────┐
│                  PROPOSED ARCHITECTURE                       │
│                  (Tier 1: Thread-Safe)                       │
├─────────────────────────────────────────────────────────────┤
│                                                              │
│  ┌────────┐      ┌────────┐      ┌────────┐                │
│  │Thread A│      │Thread B│      │Thread C│                │
│  └───┬────┘      └───┬────┘      └───┬────┘                │
│      │               │               │                      │
│      │   ┌───────────────────────┐   │                     │
│      ├──►│   Internal RLock      │◄──┤                     │
│      │   │   RevisionList        │   │                     │
│      │   │   - Thread-safe ops   │   │                     │
│      │   └───────────────────────┘   │                     │
│      │               │               │                      │
│      │   ┌───────────────────────┐   │                     │
│      ├──►│ Atomic File Operation │◄──┤                     │
│      │   │  - Hold lock during   │   │                     │
│      │   │    read-modify-write  │   │                     │
│      │   │  - Temp file + rename │   │                     │
│      │   └───────────────────────┘   │                     │
│      │               │               │                      │
│      v               v               v                      │
│   ✅ RESULT: All revisions preserved [r1,r2,r3,r4,r5]      │
│                                                              │
└─────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────┐
│                  PROPOSED ARCHITECTURE                       │
│           (Tier 3: Distributed Multi-Server)                 │
├─────────────────────────────────────────────────────────────┤
│                                                              │
│  ┌──────────┐     ┌──────────┐     ┌──────────┐            │
│  │ Server 1 │     │ Server 2 │     │ Server 3 │            │
│  └────┬─────┘     └────┬─────┘     └────┬─────┘            │
│       │                │                │                   │
│       │     ┌──────────────────────┐    │                   │
│       ├────►│     Redis Cluster    │◄───┤                   │
│       │     │  Distributed Locks   │    │                   │
│       │     └──────────────────────┘    │                   │
│       │                │                │                   │
│       │     ┌──────────────────────┐    │                   │
│       └────►│   Shared Storage     │◄───┘                   │
│             │  (NFS/S3/GCS/etc)    │                        │
│             └──────────────────────┘                        │
│                        │                                     │
│   ✅ Coordination across servers + file atomicity           │
│                                                              │
└─────────────────────────────────────────────────────────────┘
```

## Architecture Comparison Table

| Feature | Current | Tier 1 (Thread-Safe) | Tier 2 (Optimistic) | Tier 3 (Distributed) |
|---------|---------|---------------------|---------------------|----------------------|
| **Thread Safety** | ❌ No | ✅ Yes (RLock) | ✅ Yes (RLock) | ✅ Yes (RLock) |
| **Multi-Process** | ⚠️ Partial (race condition) | ✅ Yes (atomic ops) | ✅ Yes (atomic ops) | ✅ Yes (atomic ops) |
| **Multi-Server** | ❌ No | ❌ No | ❌ No | ✅ Yes (Redis) |
| **Atomicity** | ❌ No | ✅ Yes | ✅ Yes | ✅ Yes |
| **Conflict Detection** | ❌ No | ❌ No | ✅ Yes (versions) | ✅ Yes (versions) |
| **Retry Strategy** | ❌ No | ❌ No | ✅ Yes (backoff) | ✅ Yes (backoff) |
| **Performance** | ⚠️ Fast but unsafe | ✅ Fast & safe | ✅ Fast & safe | ⚠️ Network overhead |
| **Complexity** | Low | Low | Medium | High |
| **Dependencies** | fasteners | fasteners | fasteners | fasteners + Redis |
| **Deployment** | Any | Any | Any | Distributed only |

## Key Concepts

### 1. Thread Safety

**Problem:**
```python
# NOT thread-safe
self._data.pop(index)      # Thread switch here!
self._data.append(entry)   # Another thread modifies _data
```

**Solution:**
```python
# Thread-safe
with self._lock:
    self._data.pop(index)      # Atomic section
    self._data.append(entry)   # Protected by lock
```

### 2. Atomic Read-Modify-Write

**Problem:**
```python
# Race condition: lock released between operations
contents = read_file_with_lock()    # Lock acquired & released
modified = modify(contents)          # NO LOCK
write_file_with_lock(modified)      # New lock acquired & released
```

**Solution:**
```python
# Atomic: lock held throughout
def atomic_update_file(path, update_func, lock_file):
    with lock:  # Single lock acquisition
        contents = read_file()
        modified = update_func(contents)
        write_file_atomic(modified)  # temp + rename
```

### 3. Distributed Coordination

**Problem:**
- File locks don't work across machines
- NFS locking is unreliable
- S3/GCS have no locking

**Solution:**
- Use Redis for distributed locks
- Fall back to file locks if Redis unavailable
- Combine both for defense-in-depth

### 4. Optimistic Locking

**Concept:**
```python
class VersionedRevisionList:
    def __init__(self):
        self._version = 0  # Increment on each change
    
    def add_revision(self, rev):
        self._version += 1  # Detect concurrent modifications
```

**Usage:**
```python
# Read
old_version = rev_list.get_version()

# Modify
rev_list.add_revision("rev1")

# Write with version check
if rev_list.get_version() != old_version:
    # Concurrent modification detected!
    retry()
```

## Implementation Checklist

### Phase 1: Thread Safety (Essential)
- [ ] Add `threading.RLock` to RevisionList
- [ ] Protect all methods with `with self._lock:`
- [ ] Add thread safety tests
- [ ] Run existing tests (ensure backward compatibility)

### Phase 2: Atomic Operations (Essential)
- [ ] Implement `atomic_update_file()` in ServerDiskAdapter
- [ ] Use temp file + `os.replace()` for atomicity
- [ ] Update ServerStore to use atomic operations
- [ ] Add concurrent access tests

### Phase 3: Versioning (Recommended)
- [ ] Add `_version` field to RevisionList
- [ ] Increment version on modifications
- [ ] Implement retry logic with exponential backoff
- [ ] Add conflict detection tests

### Phase 4: Distributed (Optional)
- [ ] Implement Redis-based distributed locks
- [ ] Add configuration for Redis
- [ ] Implement fallback strategy
- [ ] Add multi-server tests

## Code Snippets

### Minimal Thread-Safe RevisionList

```python
import threading

class RevisionList:
    def __init__(self):
        self._data = []
        self._lock = threading.RLock()
    
    def add_revision(self, revision_id):
        with self._lock:
            # ... existing logic ...
            pass
    
    def latest_revision(self):
        with self._lock:
            return self._data[-1] if self._data else None
    
    def as_list(self):
        with self._lock:
            return list(reversed(self._data))
```

### Minimal Atomic Update

```python
import os
import uuid
import fasteners

def atomic_update_file(path, update_func, lock_file):
    with fasteners.InterProcessLock(lock_file):
        # Read
        if os.path.exists(path):
            with open(path, 'r') as f:
                old = f.read()
        else:
            old = None
        
        # Modify
        result = update_func(old)
        if result is None:
            return None
        new, ret_val = result
        
        # Write atomically
        temp = path + f".tmp.{uuid.uuid4().hex}"
        with open(temp, 'w') as f:
            f.write(new)
            os.fsync(f.fileno())
        os.replace(temp, path)
        
        return ret_val
```

### Minimal Distributed Lock

```python
import redis
import uuid
import time

class DistributedLock:
    def __init__(self, redis_client):
        self.redis = redis_client
    
    def acquire(self, key, timeout=10):
        lock_key = f"lock:{key}"
        lock_value = str(uuid.uuid4())
        
        end = time.time() + timeout
        while time.time() < end:
            if self.redis.set(lock_key, lock_value, nx=True, ex=timeout):
                return lock_value
            time.sleep(0.01)
        return None
    
    def release(self, key, lock_value):
        lua = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("del", KEYS[1])
        end
        """
        self.redis.eval(lua, 1, f"lock:{key}", lock_value)
```

## Testing Strategy

### 1. Unit Tests (Must Have)

```python
def test_thread_safe_concurrent_add():
    """Test multiple threads adding revisions"""
    rev_list = RevisionList()
    
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(rev_list.add_revision, f"rev{i}") 
                  for i in range(1000)]
        for f in futures:
            f.result()
    
    assert len(rev_list.as_list()) == 1000
```

### 2. Integration Tests (Must Have)

```python
def test_atomic_file_operations():
    """Test atomic updates from multiple processes"""
    # Use multiprocessing to test inter-process locking
    with Pool(10) as pool:
        pool.map(update_revision_file, range(100))
    
    # Verify all 100 revisions present
    assert len(load_revisions()) == 100
```

### 3. Load Tests (Recommended)

```python
def test_throughput():
    """Measure updates per second"""
    start = time.time()
    
    for i in range(1000):
        store.update_last_revision(ref)
    
    duration = time.time() - start
    throughput = 1000 / duration
    
    assert throughput > 100  # At least 100 ops/sec
```

### 4. Chaos Tests (Advanced)

```python
def test_redis_failure_fallback():
    """Test that system works when Redis fails"""
    with redis_mock.failure_mode():
        # Should fall back to file locking
        result = store.update_last_revision(ref)
        assert result is not None
```

## Performance Considerations

### Lock Contention

```
Low Contention (100 TPS)      Medium Contention (1000 TPS)     High Contention (10000 TPS)
┌────────────────────┐        ┌────────────────────┐           ┌────────────────────┐
│ Fast file locks OK │   →    │ Consider sharding  │    →      │ Use Redis + shard  │
│ No Redis needed    │        │ by package name    │           │ Aggressive sharding│
└────────────────────┘        └────────────────────┘           └────────────────────┘
```

### Optimization Tips

1. **Shard by package name** - Different packages can update independently
2. **Batch updates** - If uploading multiple files, update revision once
3. **Read optimization** - Cache latest revision in memory
4. **Lock timeout tuning** - Start with 10s, adjust based on metrics

## Monitoring Dashboard

```
┌─────────────────────────────────────────────────────────┐
│             REVISION STORE METRICS                      │
├─────────────────────────────────────────────────────────┤
│                                                         │
│  Updates/sec:        [====== 450 ======]               │
│  Error Rate:         [= 0.01% =]                       │
│  Avg Lock Wait:      [== 5ms ==]                       │
│  Timeout Rate:       [= 0.001% =]                      │
│  Redis Availability: [======= 99.9% =======]           │
│                                                         │
│  Top Contended Packages:                               │
│    1. boost/1.70 - 50 conflicts/min                    │
│    2. openssl/1.1 - 30 conflicts/min                   │
│    3. zlib/1.2 - 20 conflicts/min                      │
│                                                         │
└─────────────────────────────────────────────────────────┘
```

## Troubleshooting

### Issue: High lock contention

**Symptoms:**
- Increasing lock wait times
- Timeout errors
- Slow update operations

**Solutions:**
1. Increase lock timeout
2. Implement sharding by package
3. Optimize update frequency

### Issue: Redis connection failures

**Symptoms:**
- Fallback to file locking
- Increased `redis_failure_rate` metric

**Solutions:**
1. Check Redis connectivity
2. Verify Redis configuration
3. Check Redis memory/CPU
4. Consider Redis Sentinel/Cluster

### Issue: Corrupted revision list

**Symptoms:**
- Duplicate revisions
- Missing revisions
- Parse errors

**Solutions:**
1. Check disk space
2. Verify file system integrity
3. Review logs for concurrent modification
4. Restore from backup if needed

## Migration Timeline

```
Week 1-2:   Phase 1 (Thread Safety)
            ├── Update RevisionList
            ├── Add tests
            └── Deploy to staging

Week 3-4:   Phase 2 (Atomic Operations)
            ├── Update ServerDiskAdapter
            ├── Update ServerStore
            ├── Add integration tests
            └── Deploy to staging

Week 5-6:   Phase 3 (Testing & Monitoring)
            ├── Load testing
            ├── Add monitoring
            ├── Deploy to 10% production
            └── Monitor for 1 week

Week 7-8:   Phase 4 (Production Rollout)
            ├── Deploy to 50% production
            ├── Monitor for 1 week
            ├── Deploy to 100% production
            └── Remove old code paths

Week 9-12:  Phase 5 (Optional: Distributed)
            ├── Implement Redis coordination
            ├── Test multi-server deployment
            ├── Deploy to distributed servers
            └── Final cleanup
```

## Success Metrics

After migration, expect:

- ✅ **Zero** lost revision updates
- ✅ **Zero** corruption errors
- ✅ **< 1%** error rate under normal load
- ✅ **< 100ms** p99 latency for updates
- ✅ **> 1000** updates/sec throughput (per server)

## Conclusion

The proposed architecture provides:

1. **Thread Safety** - Internal locking prevents intra-process races
2. **Atomicity** - Hold lock during entire read-modify-write cycle
3. **Distribution** - Optional Redis coordination for multi-server
4. **Reliability** - Conflict detection and retry strategies
5. **Performance** - Minimal overhead with proper locking
6. **Scalability** - Shard by package for higher throughput

Choose the tier that matches your deployment:
- **Single server, multi-threaded**: Tier 1 (Thread-Safe)
- **Single server, high concurrency**: Tier 2 (Optimistic)
- **Multi-server**: Tier 3 (Distributed)

All tiers are backward compatible and can be deployed incrementally.
