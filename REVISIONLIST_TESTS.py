"""
Comprehensive tests demonstrating concurrency issues and validating solutions.

This test suite:
1. Demonstrates race conditions in the original implementation
2. Validates thread-safety of new implementations
3. Tests distributed coordination mechanisms
4. Provides performance benchmarks
"""

import threading
import time
import tempfile
import os
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
import pytest


# Mock imports for testing without full Conan environment
class MockRevisionTimestamp:
    """Mock timestamp generator"""
    _counter = 0
    _lock = threading.Lock()
    
    @classmethod
    def now(cls):
        with cls._lock:
            cls._counter += 1
            return time.time() + cls._counter * 0.001


def mock_revision_timestamp_now():
    return MockRevisionTimestamp.now()


# Inject mock
import sys
from unittest.mock import Mock

# Create mock module structure
mock_conan = Mock()
mock_conan.internal.util.dates.revision_timestamp_now = mock_revision_timestamp_now
sys.modules['conan'] = mock_conan
sys.modules['conan.internal'] = mock_conan.internal
sys.modules['conan.internal.util'] = mock_conan.internal.util
sys.modules['conan.internal.util.dates'] = mock_conan.internal.util.dates


# Now import our implementations
from REVISIONLIST_IMPLEMENTATIONS import (
    ThreadSafeRevisionList,
    VersionedRevisionList,
    CRDTRevisionList,
    AtomicServerDiskAdapter
)


# ============================================================================
# Tests for Current Implementation Issues
# ============================================================================

class TestOriginalImplementationIssues:
    """Demonstrate race conditions in original RevisionList"""
    
    def test_concurrent_add_race_condition(self):
        """
        Demonstrate that concurrent adds can cause issues without proper locking.
        This test uses the original (unsafe) pattern to show the problem.
        """
        from collections import namedtuple
        _RevisionEntry = namedtuple("RevisionEntry", "revision time")
        
        class UnsafeRevisionList:
            """Original implementation without thread safety"""
            def __init__(self):
                self._data = []
            
            def add_revision(self, revision_id):
                # Simulate the original implementation
                lt = self.latest_revision()
                if lt and lt.revision == revision_id:
                    return
                
                # Simulate some processing time (makes race more likely)
                time.sleep(0.001)
                
                index = self._find_revision_index(revision_id)
                if index is not None:
                    self._data.pop(index)
                
                self._data.append(_RevisionEntry(revision_id, time.time()))
            
            def latest_revision(self):
                if not self._data:
                    return None
                return self._data[-1]
            
            def _find_revision_index(self, revision_id):
                for i, rev in enumerate(self._data):
                    if rev.revision == revision_id:
                        return i
                return None
            
            def as_list(self):
                return list(reversed(self._data))
        
        # Test with concurrent access
        unsafe_list = UnsafeRevisionList()
        errors = []
        
        def add_many_revisions(start_id):
            try:
                for i in range(10):
                    unsafe_list.add_revision(f"rev{start_id}_{i}")
            except Exception as e:
                errors.append(e)
        
        threads = []
        for i in range(10):
            t = threading.Thread(target=add_many_revisions, args=(i,))
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        # The unsafe implementation might have various issues:
        # - Lost updates
        # - Duplicate entries (less likely but possible)
        # - Corrupted data structure
        revisions = unsafe_list.as_list()
        
        print(f"Unsafe implementation results:")
        print(f"  Total revisions added (attempted): 100")
        print(f"  Total revisions in list: {len(revisions)}")
        print(f"  Errors encountered: {len(errors)}")
        
        # With race conditions, we might not get all 100 revisions
        # This demonstrates the problem!


# ============================================================================
# Tests for Thread-Safe Implementation
# ============================================================================

class TestThreadSafeRevisionList:
    """Test the thread-safe implementation"""
    
    def test_basic_operations(self):
        """Test basic add/get operations"""
        rev_list = ThreadSafeRevisionList()
        
        assert rev_list.add_revision("rev1") is True
        assert rev_list.add_revision("rev2") is True
        assert rev_list.add_revision("rev1") is False  # Duplicate
        
        latest = rev_list.latest_revision()
        assert latest.revision == "rev2"
        
        all_revs = rev_list.as_list()
        assert len(all_revs) == 2
        assert all_revs[0].revision == "rev2"  # Latest first
    
    def test_concurrent_adds_thread_safe(self):
        """Test that concurrent adds work correctly with locking"""
        rev_list = ThreadSafeRevisionList()
        
        def add_revisions(start_id, count):
            for i in range(count):
                rev_list.add_revision(f"rev{start_id}_{i}")
        
        threads = []
        for i in range(10):
            t = threading.Thread(target=add_revisions, args=(i, 10))
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        revisions = rev_list.as_list()
        revision_ids = [r.revision for r in revisions]
        
        # Should have exactly 100 unique revisions
        assert len(revisions) == 100
        assert len(set(revision_ids)) == 100  # All unique
        
        print(f"Thread-safe implementation:")
        print(f"  Successfully added 100 revisions concurrently")
    
    def test_concurrent_read_write(self):
        """Test concurrent reads and writes"""
        rev_list = ThreadSafeRevisionList()
        results = {'reads': 0, 'writes': 0, 'errors': []}
        
        def writer():
            try:
                for i in range(50):
                    rev_list.add_revision(f"rev{i}")
                    results['writes'] += 1
            except Exception as e:
                results['errors'].append(e)
        
        def reader():
            try:
                for _ in range(100):
                    rev_list.latest_revision()
                    rev_list.as_list()
                    results['reads'] += 1
            except Exception as e:
                results['errors'].append(e)
        
        threads = []
        # Start writers
        for _ in range(5):
            t = threading.Thread(target=writer)
            threads.append(t)
            t.start()
        
        # Start readers
        for _ in range(10):
            t = threading.Thread(target=reader)
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        assert len(results['errors']) == 0
        print(f"Concurrent read/write test:")
        print(f"  Writes: {results['writes']}")
        print(f"  Reads: {results['reads']}")
        print(f"  Errors: {len(results['errors'])}")
    
    def test_serialization(self):
        """Test loads/dumps with threading"""
        rev_list = ThreadSafeRevisionList()
        rev_list.add_revision("rev1")
        rev_list.add_revision("rev2")
        
        # Serialize
        serialized = rev_list.dumps()
        
        # Deserialize
        loaded = ThreadSafeRevisionList.loads(serialized)
        
        assert loaded.latest_revision().revision == "rev2"
        assert len(loaded.as_list()) == 2


# ============================================================================
# Tests for Versioned Implementation
# ============================================================================

class TestVersionedRevisionList:
    """Test versioned implementation with optimistic locking"""
    
    def test_version_increments(self):
        """Test that version increments on changes"""
        rev_list = VersionedRevisionList()
        
        assert rev_list.get_version() == 0
        
        rev_list.add_revision("rev1")
        assert rev_list.get_version() == 1
        
        rev_list.add_revision("rev2")
        assert rev_list.get_version() == 2
        
        # Adding same revision shouldn't increment
        rev_list.add_revision("rev2")
        assert rev_list.get_version() == 2
    
    def test_conflict_detection(self):
        """Test that we can detect conflicting changes"""
        # Initial state
        rev_list1 = VersionedRevisionList()
        rev_list1.add_revision("rev1")
        v1 = rev_list1.get_version()
        
        # Serialize and create two instances
        serialized = rev_list1.dumps()
        
        rev_list_a = VersionedRevisionList.loads(serialized)
        rev_list_b = VersionedRevisionList.loads(serialized)
        
        # Both have same version
        assert rev_list_a.get_version() == rev_list_b.get_version()
        
        # A makes a change
        rev_list_a.add_revision("rev2")
        
        # B makes a different change
        rev_list_b.add_revision("rev3")
        
        # Now they have different versions
        assert rev_list_a.get_version() != rev_list_b.get_version()
        
        # In a real system, when writing back, we'd detect the version mismatch
        print(f"Conflict detection:")
        print(f"  Original version: {v1}")
        print(f"  List A version: {rev_list_a.get_version()}")
        print(f"  List B version: {rev_list_b.get_version()}")
    
    def test_backward_compatibility(self):
        """Test loading old format without version field"""
        old_format = '{"revisions": [{"revision": "rev1", "time": 100}]}'
        
        rev_list = VersionedRevisionList.loads(old_format)
        
        assert rev_list.get_version() == 0  # Defaults to 0
        assert rev_list.latest_revision().revision == "rev1"
        
        # After modification, version increments
        rev_list.add_revision("rev2")
        assert rev_list.get_version() == 1


# ============================================================================
# Tests for CRDT Implementation
# ============================================================================

class TestCRDTRevisionList:
    """Test CRDT implementation for distributed systems"""
    
    def test_basic_crdt_operations(self):
        """Test basic CRDT operations"""
        crdt = CRDTRevisionList("server1")
        
        crdt.add_revision("rev1", timestamp=100)
        crdt.add_revision("rev2", timestamp=101)
        
        revisions = crdt.as_list()
        assert len(revisions) == 2
        assert revisions[0] == "rev2"  # Latest first (by timestamp)
    
    def test_crdt_merge_convergence(self):
        """Test that two CRDTs converge after merge"""
        server1 = CRDTRevisionList("server1")
        server2 = CRDTRevisionList("server2")
        
        # Each server adds different revisions
        server1.add_revision("rev1", timestamp=100)
        server1.add_revision("rev2", timestamp=102)
        
        server2.add_revision("rev3", timestamp=101)
        server2.add_revision("rev4", timestamp=103)
        
        # Before merge - different states
        assert len(server1.as_list()) == 2
        assert len(server2.as_list()) == 2
        
        # Merge in both directions
        server1.merge(server2)
        server2.merge(server1)
        
        # After merge - same state (convergence!)
        list1 = server1.as_list()
        list2 = server2.as_list()
        
        assert len(list1) == 4
        assert len(list2) == 4
        assert list1 == list2  # Converged!
        
        # Order should be by timestamp
        assert list1[0] == "rev4"  # timestamp 103
        assert list1[1] == "rev2"  # timestamp 102
        assert list1[2] == "rev3"  # timestamp 101
        assert list1[3] == "rev1"  # timestamp 100
        
        print(f"CRDT convergence test:")
        print(f"  Server1 state: {list1}")
        print(f"  Server2 state: {list2}")
        print(f"  States match: {list1 == list2}")
    
    def test_crdt_concurrent_adds(self):
        """Test concurrent adds with conflict resolution"""
        server1 = CRDTRevisionList("server1")
        server2 = CRDTRevisionList("server2")
        
        # Both servers add the same revision at different times
        server1.add_revision("rev1", timestamp=100)
        server2.add_revision("rev1", timestamp=101)  # Later
        
        # Merge
        server1.merge(server2)
        server2.merge(server1)
        
        # Should converge to the later timestamp
        list1 = server1.as_list()
        list2 = server2.as_list()
        
        assert list1 == list2
        assert len(list1) == 1
        assert list1[0] == "rev1"
    
    def test_crdt_associativity(self):
        """Test that merge order doesn't matter (associativity)"""
        s1 = CRDTRevisionList("server1")
        s2 = CRDTRevisionList("server2")
        s3 = CRDTRevisionList("server3")
        
        s1.add_revision("rev1", timestamp=100)
        s2.add_revision("rev2", timestamp=101)
        s3.add_revision("rev3", timestamp=102)
        
        # Merge path 1: (s1 + s2) + s3
        temp1 = CRDTRevisionList("temp1")
        temp1.merge(s1)
        temp1.merge(s2)
        temp1.merge(s3)
        
        # Merge path 2: s1 + (s2 + s3)
        temp2 = CRDTRevisionList("temp2")
        temp2.merge(s2)
        temp2.merge(s3)
        temp2.merge(s1)
        
        # Results should be identical
        assert temp1.as_list() == temp2.as_list()


# ============================================================================
# Tests for Atomic Storage Adapter
# ============================================================================

class TestAtomicServerDiskAdapter:
    """Test atomic file operations"""
    
    def test_atomic_update_basic(self):
        """Test basic atomic update"""
        with tempfile.TemporaryDirectory() as tmpdir:
            adapter = AtomicServerDiskAdapter("http://example.com", tmpdir)
            file_path = os.path.join(tmpdir, "test.txt")
            lock_path = file_path + ".lock"
            
            # Create initial file
            def create_file(old_contents):
                assert old_contents is None  # File doesn't exist
                return ("initial content", "created")
            
            result = adapter.atomic_update_file(file_path, create_file, lock_path)
            assert result == "created"
            assert os.path.exists(file_path)
            
            # Update file
            def update_file(old_contents):
                assert old_contents == "initial content"
                return ("updated content", "updated")
            
            result = adapter.atomic_update_file(file_path, update_file, lock_path)
            assert result == "updated"
            
            with open(file_path) as f:
                assert f.read() == "updated content"
    
    def test_atomic_update_concurrent(self):
        """Test concurrent atomic updates"""
        with tempfile.TemporaryDirectory() as tmpdir:
            adapter = AtomicServerDiskAdapter("http://example.com", tmpdir)
            file_path = os.path.join(tmpdir, "counter.txt")
            lock_path = file_path + ".lock"
            
            # Initialize counter
            def init_counter(old_contents):
                return ("0", None)
            
            adapter.atomic_update_file(file_path, init_counter, lock_path)
            
            # Increment counter from multiple threads
            def increment_counter():
                def do_increment(old_contents):
                    value = int(old_contents)
                    new_value = value + 1
                    return (str(new_value), new_value)
                
                return adapter.atomic_update_file(file_path, do_increment, lock_path)
            
            # Run 100 increments across 10 threads
            with ThreadPoolExecutor(max_workers=10) as executor:
                futures = [executor.submit(increment_counter) for _ in range(100)]
                results = [f.result() for f in as_completed(futures)]
            
            # Final value should be exactly 100
            with open(file_path) as f:
                final_value = int(f.read())
            
            assert final_value == 100
            print(f"Atomic counter test: final value = {final_value}")
    
    def test_atomic_update_revision_list(self):
        """Test atomic update with actual RevisionList"""
        with tempfile.TemporaryDirectory() as tmpdir:
            adapter = AtomicServerDiskAdapter("http://example.com", tmpdir)
            file_path = os.path.join(tmpdir, "revisions.txt")
            lock_path = file_path + ".lock"
            
            # Add revisions concurrently
            def add_revision(rev_id):
                def do_add(old_contents):
                    if old_contents:
                        rev_list = ThreadSafeRevisionList.loads(old_contents)
                    else:
                        rev_list = ThreadSafeRevisionList()
                    
                    changed = rev_list.add_revision(rev_id)
                    if not changed:
                        return None
                    
                    return (rev_list.dumps(), rev_list)
                
                return adapter.atomic_update_file(file_path, do_add, lock_path)
            
            # Add 50 revisions concurrently
            with ThreadPoolExecutor(max_workers=10) as executor:
                futures = [executor.submit(add_revision, f"rev{i}") for i in range(50)]
                for f in as_completed(futures):
                    f.result()
            
            # Read final state
            contents = adapter.read_file(file_path, lock_path)
            final_list = ThreadSafeRevisionList.loads(contents)
            revisions = final_list.as_list()
            
            assert len(revisions) == 50
            print(f"Atomic RevisionList test: {len(revisions)} revisions added")


# ============================================================================
# Performance Benchmarks
# ============================================================================

class TestPerformance:
    """Benchmark different implementations"""
    
    def test_benchmark_thread_safe(self):
        """Benchmark thread-safe implementation"""
        rev_list = ThreadSafeRevisionList()
        
        start = time.time()
        for i in range(1000):
            rev_list.add_revision(f"rev{i}")
        duration = time.time() - start
        
        print(f"\nThread-safe benchmark:")
        print(f"  1000 sequential adds: {duration:.3f}s")
        print(f"  Rate: {1000/duration:.0f} ops/sec")
    
    def test_benchmark_concurrent(self):
        """Benchmark concurrent operations"""
        rev_list = ThreadSafeRevisionList()
        
        def add_many(start, count):
            for i in range(start, start + count):
                rev_list.add_revision(f"rev{i}")
        
        start = time.time()
        threads = []
        for i in range(10):
            t = threading.Thread(target=add_many, args=(i*100, 100))
            threads.append(t)
            t.start()
        
        for t in threads:
            t.join()
        
        duration = time.time() - start
        
        print(f"\nConcurrent benchmark:")
        print(f"  1000 concurrent adds (10 threads): {duration:.3f}s")
        print(f"  Rate: {1000/duration:.0f} ops/sec")
    
    def test_benchmark_crdt_merge(self):
        """Benchmark CRDT merge operations"""
        server1 = CRDTRevisionList("server1")
        server2 = CRDTRevisionList("server2")
        
        # Each server has 500 revisions
        for i in range(500):
            server1.add_revision(f"rev{i*2}", timestamp=i*2)
            server2.add_revision(f"rev{i*2+1}", timestamp=i*2+1)
        
        start = time.time()
        server1.merge(server2)
        duration = time.time() - start
        
        print(f"\nCRDT merge benchmark:")
        print(f"  Merge 500+500 revisions: {duration:.3f}s")


# ============================================================================
# Main test runner
# ============================================================================

def run_all_tests():
    """Run all tests and print results"""
    print("=" * 70)
    print("REVISIONLIST CONCURRENCY TESTS")
    print("=" * 70)
    
    # Run tests
    pytest.main([__file__, "-v", "-s"])


if __name__ == "__main__":
    run_all_tests()
