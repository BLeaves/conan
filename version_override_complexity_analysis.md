# Runtime Complexity Analysis: Version Range Override Resolution

## Overview

The runtime complexity of resolving version range overrides in the `test_override` method increases significantly as the number of packages and overrides grows due to **recursive downstream traversal** and **repeated conflict checking**.

## Key Components Involved

### 1. Test Case Location
- **File**: `test/integration/graph/version_ranges/version_range_override_test.py`
- **Class**: `TestVersionRangeOverrideFail`
- **Method**: `test_override()` (line 57)

This test creates a diamond dependency structure with version ranges and overrides:
```
pkga -> ros_perception  -> ros_core
   \-----> pkgb  -----------/
```

### 2. Core Algorithm Components

#### A. `check_downstream_exists()` - Primary Bottleneck
**Location**: `conan/internal/graph/graph.py`, line 174

**Purpose**: Checks if a requirement already exists in the dependency graph downstream

**Algorithm Flow**:
```python
def check_downstream_exists(self, require):
    # 1. Check against self (O(1))
    if self.ref is not None and require.ref.name == self.ref.name:
        # ... loop detection logic
        
    # 2. Check transitive_deps dictionary (O(1) average)
    prev = self.transitive_deps.get(require)
    
    # 3. RECURSIVE downstream traversal (O(D) where D = depth)
    if self.dependants:
        dependant = self.dependants[0]
        down_require = dependant.require.transform_downstream(...)
        if down_require is not None:
            return source_node.check_downstream_exists(down_require) or result
```

**Complexity per call**: O(D) where D is the dependency chain depth

#### B. `propagate_downstream()` - Propagation Cost
**Location**: `conan/internal/graph/graph.py`, line 116

**Purpose**: Propagates requirements through the dependency graph to detect conflicts

**Algorithm Flow**:
```python
def propagate_downstream(self, require, node, visibility_conflicts, src_node=None):
    # 1. Check existing transitive_deps (O(1))
    existing = self.transitive_deps.get(require)
    
    # 2. Update transitive_deps (O(1) amortized for dict operations)
    self.transitive_deps[require] = TransitiveRequirement(require, node)
    
    # 3. RECURSIVE downstream propagation (O(D))
    if self.dependants:
        down_require = d.require.transform_downstream(...)
        if down_require is not None:
            d.src.propagate_downstream(down_require, node, visibility_conflicts)
```

**Complexity per call**: O(D) where D is the dependency chain depth

#### C. `_expand_require()` - Main Expansion Loop
**Location**: `conan/internal/graph/graph_builder.py`, line 71

**Critical Section** (lines 77-98):
```python
def _expand_require(self, require, node, graph, profile_host, profile_build, graph_lock):
    self._deduce_host_version(require, node)
    
    # CALLS check_downstream_exists for EVERY requirement
    previous = node.check_downstream_exists(require)  # O(D)
    
    if previous is not None:
        prev_require, prev_node, base_previous = previous
        
        # Override/force conflict resolution
        if prev_require.force or prev_require.override:
            # Update override references
            require.overriden_ref = require.overriden_ref or require.ref.copy()
            require.override_ref = ...
        else:
            # Version conflict checking
            self._conflicting_version(require, node, prev_require, ...)
```

#### D. Graph Building Loop
**Location**: `conan/internal/graph/graph_builder.py`, lines 47-62

```python
open_requires = deque((r, root_node) for r in rs)
while open_requires:
    (require, node) = open_requires.popleft()
    if require.override:
        continue
    
    # CALLS _expand_require for EVERY requirement
    new_node = self._expand_require(require, node, dep_graph, ...)  # O(D)
    
    if new_node:
        newr = self._initialize_requires(new_node, ...)
        open_requires.extendleft((r, new_node) for r in reversed(newr))
```

## Complexity Analysis

### Time Complexity

For a dependency graph with:
- **N** = total number of packages
- **R** = average number of requirements per package
- **O** = number of override requirements
- **D** = maximum dependency chain depth

**Overall Complexity**: **O(N × R × D)**

**Breakdown**:

1. **Graph building loop**: Iterates through all requirements
   - Total requirements: N × R
   
2. **Per requirement processing** (`_expand_require`):
   - `check_downstream_exists()`: O(D) - recursive traversal
   - Conflict resolution: O(1)
   
3. **Override propagation** (when closing diamonds):
   - `propagate_downstream()`: O(D) - recursive traversal
   - Called for each transitive dependency when diamonds form

4. **With overrides**:
   - Overrides don't create new nodes but still trigger `check_downstream_exists`
   - Each override can cause re-checking of existing dependencies
   - Additional overhead: O(O × D) for override conflict resolution

**Worst-case scenario**: Deep dependency chains with many diamond patterns and overrides
- **Complexity**: O(N × R × D + O × D)
- When O is proportional to N×R: **O(N² × D)** in practice

### Why Complexity Grows with Packages and Overrides

1. **Linear growth in packages (N)**:
   - More packages = more requirements to process
   - More nodes in the graph to traverse

2. **Quadratic behavior with overrides**:
   - Each override triggers downstream checking
   - In diamond patterns, multiple paths to the same package must be reconciled
   - More overrides = more conflict resolution passes

3. **Dependency depth multiplier (D)**:
   - Each `check_downstream_exists` call traverses from current node to root
   - Deeper chains = more recursive calls per requirement
   - D typically grows as log(N) but can be linear in pathological cases

4. **Dictionary lookup efficiency**:
   - `transitive_deps.get(require)` uses `Requirement.__hash__()` and `__eq__()`
   - These compare by package name only (not version)
   - **Collision problem**: All version ranges of same package hash to same value
   - When many overrides target the same package, dict lookups degrade from O(1) to O(k) where k = number of colliding requirements

## Example from test_override

The test creates this scenario:
```
pkga/0.1
├── ros_perception/[~1.1]  -> resolves to 1.1.4
│   └── ros_core/1.1.4
└── pkgb/[~0]  -> resolves to 0.1
    └── ros_core/[~1.1]  -> resolves to 1.1.4
```

Then adds override:
```python
.with_requirement("ros_core/pr-53@3rdparty/snapshot", override=True)
```

**Processing steps**:
1. Build initial graph (4 packages, 3 requirements): ~12 `check_downstream_exists` calls
2. Apply override: Traverse graph to find all `ros_core` references
3. Re-resolve conflicts: Check each path to ensure override compatibility
4. Propagate changes: Update all downstream dependencies

**Complexity for this test**:
- N = 4 packages
- R = ~1.5 requirements per package
- D = 3 (depth)
- O = 1 override

**Estimated operations**: ~18-24 recursive traversals

**If scaled to 100 packages with 10 overrides**:
- Estimated operations: ~4,500-15,000 recursive traversals

## Optimization Opportunities

### 1. Cache Downstream Check Results
**Current**: Every `check_downstream_exists` traverses from node to root
**Improvement**: Cache results per (node, require) pair
**Benefit**: O(D) → O(1) for repeated checks

### 2. Bulk Override Resolution
**Current**: Overrides processed individually during graph traversal
**Improvement**: Pre-compute override mappings before graph building
**Benefit**: Reduce redundant conflict checks

### 3. Improved Hash Function for Requirements
**Current**: Hashing by name only causes collisions with version ranges
**Improvement**: Include version range in hash for better distribution
**Benefit**: Better dictionary performance with many version variants

### 4. Early Pruning
**Current**: Full graph traversal even when override clearly applies
**Improvement**: Mark override-affected subtrees and skip unchanged branches
**Benefit**: Reduce unnecessary recursion depth

### 5. Topological Ordering
**Current**: Breadth-first with repeated downstream checks
**Improvement**: Build graph in topological order to minimize back-checking
**Benefit**: Each node only checks previously processed nodes

## Conclusion

The runtime complexity increases **quadratically** (O(N² × D)) as packages and overrides grow due to:

1. **Recursive downstream traversal** for every requirement
2. **Repeated conflict checking** when closing dependency diamonds
3. **Override propagation** requiring graph re-traversal
4. **Hash collisions** in transitive_deps dictionaries with version ranges

The most impactful optimization would be **caching downstream check results**, which could reduce the effective complexity from O(N² × D) to O(N × D) for typical dependency graphs.
