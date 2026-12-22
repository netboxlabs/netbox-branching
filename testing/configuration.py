###################################################################
#  This file serves as a base configuration for testing purposes  #
#  only. It is not intended for production use.                   #
###################################################################
from netbox_branching.utilities import DynamicSchemaDict

ALLOWED_HOSTS = ['*']

DATABASES = DynamicSchemaDict(
    {
        'default': {
            'NAME': 'netbox',
            'USER': 'netbox',
            'PASSWORD': 'netbox',
            'HOST': 'localhost',
            'PORT': '',
            'CONN_MAX_AGE': 300,
            # Own test database, so concurrent suites of other projects never collide.
            'TEST': {
                'NAME': 'test_netbox_branching',
            },
        },
    }
)

DATABASE_ROUTERS = [
    'netbox_branching.database.BranchAwareRouter',
]

PLUGINS = [
    'netbox_branching',
    # Fixture models for the test suite (testing/branching_test_plugin)
    'branching_test_plugin',
]

PLUGINS_CONFIG = {
    'netbox_branching': {
        'exempt_models': [
            'branching_test_plugin.globalrecord',
        ],
    },
}

REDIS = {
    # Not NetBox's default 0 and 1, so tests never share queues or cache with a NetBox that uses them.
    'tasks': {
        'HOST': 'localhost',
        'PORT': 6379,
        'PASSWORD': '',
        'DATABASE': 15,
        'SSL': False,
    },
    'caching': {
        'HOST': 'localhost',
        'PORT': 6379,
        'PASSWORD': '',
        'DATABASE': 14,
        'SSL': False,
    },
}

SECRET_KEY = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'

API_TOKEN_PEPPERS = {
    1: 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789',
}

# NetBox's manage.py makemigrations refuses to run in non-developer setups.
# This testing config is dev/test only; safe to enable unconditionally.
DEVELOPER = True
