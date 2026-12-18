"""
Primary key allocation for objects created in a branch.

Merge and revert replay each branch object's primary key verbatim against main, so a key
handed out in a branch must not be one main, or another branch, hands out too. The NetBox
primary key allocator registered here hands every object bound for a branch connection to
the backend's ``allocate_pks()``, which draws the key from main's sequence for its table.
"""

from django.db import DEFAULT_DB_ALIAS

__all__ = ('allocate_branch_pks',)


def allocate_branch_pks(model, count, using):
    """
    Supply ``count`` primary keys for new ``model`` objects being written to a branch
    connection, or None to let the database assign them.

    Deciding by ``using`` is exact, whatever put the object there: the router sending a
    branchable model to the active branch, a change record or many-to-many row following its
    parent, a sync writing to the branch explicitly, or a data migration run against it.
    """
    if using is None or using == DEFAULT_DB_ALIAS:
        return None

    from netbox_branching.backends import get_branching_backend

    backend = get_branching_backend(required=False)
    if backend is None or not backend.owns_connection_alias(using):
        return None
    return backend.allocate_pks(model, count, using)
