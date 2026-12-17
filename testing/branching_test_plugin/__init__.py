"""
A NetBox plugin that exists only for netbox_branching's test suite. testing/configuration.py loads it, so its
models get tables in the test database. It is never packaged.
"""

from netbox.plugins import PluginConfig


class BranchingTestPluginConfig(PluginConfig):
    name = 'branching_test_plugin'
    verbose_name = 'Branching test plugin'
    description = 'Fixture models for the netbox_branching test suite'
    version = '0.0.0'
    base_url = 'branching-test-plugin'


config = BranchingTestPluginConfig
