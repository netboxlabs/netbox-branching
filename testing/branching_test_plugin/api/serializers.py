from rest_framework import serializers

from branching_test_plugin.models import BranchedRecord, GlobalRecord

__all__ = (
    'BranchedRecordSerializer',
    'GlobalRecordSerializer',
)


# NetBox serializes a change-logged object when it queues an event for its creation, update or deletion, and finds the
# serializer by name in the plugin's api.serializers module.


class BranchedRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = BranchedRecord
        fields = ('id', 'name')


class GlobalRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = GlobalRecord
        fields = ('id', 'name', 'site', 'region')
