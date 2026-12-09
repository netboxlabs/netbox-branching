"""
Tests for Branch merge functionality with ObjectChange collapsing using squash merge strategy.
"""

import uuid

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import RequestFactory
from django.urls import reverse

from circuits.models import Circuit, CircuitTermination, CircuitType, Provider
from dcim.models import Device, Interface, Location, MACAddress, Region, Site, VirtualChassis
from ipam.models import IPAddress
from netbox.context_managers import event_tracking
from netbox_branching.choices import BranchMergeStrategyChoices, BranchStatusChoices
from netbox_branching.models import ObjectChange
from netbox_branching.tests.utils import FastTeardownTransactionTestCase
from netbox_branching.utilities import activate_branch

from .test_iterative_merge import BaseMergeTests

User = get_user_model()


class SquashMergeTestCase(BaseMergeTests, FastTeardownTransactionTestCase):
    """Test cases for Branch merge with ObjectChange collapsing and ordering using squash strategy."""

    MERGE_STRATEGY = BranchMergeStrategyChoices.SQUASH

    def test_merge_delete_then_create_same_slug(self):
        """
        Test delete object, then create object with same unique constraint value (slug) with merge and revert.
        Merge: deletes old object and creates new object with same slug
        Revert: deletes new object and restores original object
        """
        # Create site in main
        site1 = Site.objects.create(name='Site 1', slug='site-1')
        site1_id = site1.id
        original_name = site1.name

        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()  # Set request id for ObjectChange tracking
        request.user = self.user

        # In branch: delete old site, create new site with same slug
        with activate_branch(branch), event_tracking(request):
            Site.objects.get(id=site1_id).delete()
            site2 = Site.objects.create(name='Site 1 New', slug='site-1')
            site2_id = site2.id

        # Verify branch state
        with activate_branch(branch):
            self.assertEqual(Site.objects.count(), 1)
            self.assertEqual(Site.objects.get(id=site2_id).name, 'Site 1 New')

        # Merge branch - should succeed with new ordering
        branch.merge(user=self.user, commit=True)

        # Verify main schema
        self.assertEqual(Site.objects.count(), 1)
        site = Site.objects.get(slug='site-1')
        self.assertEqual(site.id, site2_id)
        self.assertEqual(site.name, 'Site 1 New')
        self.assertFalse(Site.objects.filter(id=site1_id).exists())

        # Verify branch status
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify revert deleted new object and restored original
        self.assertEqual(Site.objects.count(), 1)
        self.assertTrue(Site.objects.filter(id=site1_id).exists())
        self.assertFalse(Site.objects.filter(id=site2_id).exists())
        site1_restored = Site.objects.get(id=site1_id)
        self.assertEqual(site1_restored.name, original_name)
        self.assertEqual(site1_restored.slug, 'site-1')

    def test_merge_slug_rename_then_create(self):
        """
        Test update object's unique field, then create new object with old value with merge and revert.
        Merge: updates first object's slug and creates new object with old slug
        Revert: deletes new object and restores old slug on first object
        """
        # Create site in main
        site1 = Site.objects.create(name='Site 1', slug='site-1')
        site1_id = site1.id
        original_slug = site1.slug

        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()  # Set request id for ObjectChange tracking
        request.user = self.user

        # In branch: rename site1 slug, create new site with old slug
        with activate_branch(branch), event_tracking(request):
            site1 = Site.objects.get(id=site1_id)
            site1.snapshot()
            site1.slug = 'site-1-renamed'
            site1.save()

            site2 = Site.objects.create(name='Site 2', slug='site-1')
            site2_id = site2.id

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify main schema
        self.assertEqual(Site.objects.count(), 2)

        site1 = Site.objects.get(id=site1_id)
        self.assertEqual(site1.slug, 'site-1-renamed')

        site2 = Site.objects.get(id=site2_id)
        self.assertEqual(site2.slug, 'site-1')

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify revert deleted new object and restored old slug
        self.assertEqual(Site.objects.count(), 1)
        self.assertFalse(Site.objects.filter(id=site2_id).exists())
        site1_restored = Site.objects.get(id=site1_id)
        self.assertEqual(site1_restored.slug, original_slug)

    def test_merge_conflicting_slug_create_update_delete(self):
        """
        Test create object with conflicting unique constraint, update it, then delete it with merge and revert.
        Merge: skips branch object (collapsed to no-op)
        Revert: no-op since object was never created in main
        """
        # Create branch
        branch = self._create_and_provision_branch()

        # In main: create site with slug that will conflict
        site_main = Site.objects.create(name='Main Site', slug='conflict-slug')
        site_main_id = site_main.id

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: create site with same slug (conflicts), update it, then delete it
        with activate_branch(branch), event_tracking(request):
            site_branch = Site.objects.create(name='Branch Site', slug='conflict-slug')
            site_branch_id = site_branch.id

            # Update description
            site_branch.snapshot()
            site_branch.description = 'Updated in branch'
            site_branch.save()

            # Delete the site
            site_branch.delete()

        # Merge branch - should succeed (branch site is skipped)
        branch.merge(user=self.user, commit=True)

        # Verify main schema - only main site exists
        self.assertTrue(Site.objects.filter(id=site_main_id).exists())
        self.assertFalse(Site.objects.filter(id=site_branch_id).exists())
        self.assertEqual(Site.objects.filter(slug='conflict-slug').count(), 1)

        # Verify branch status
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify no changes occurred (object was never created in main)
        self.assertTrue(Site.objects.filter(id=site_main_id).exists())
        self.assertFalse(Site.objects.filter(id=site_branch_id).exists())
        self.assertEqual(Site.objects.filter(slug='conflict-slug').count(), 1)

    def test_merge_slug_update_causes_then_resolves_conflict(self):
        """
        Test create object, update to conflicting unique constraint, then update to resolve with merge and revert.
        Merge: creates object with final non-conflicting slug
        Revert: deletes the created object
        """
        # Create branch
        branch = self._create_and_provision_branch()

        # In main: create site that will have slug conflict
        site_main = Site.objects.create(name='Main Site', slug='conflict-slug')
        site_main_id = site_main.id

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: create site with non-conflicting slug, update to conflict, then resolve
        with activate_branch(branch), event_tracking(request):
            site_branch = Site.objects.create(name='Branch Site', slug='no-conflict')
            site_branch_id = site_branch.id

            # Update to conflicting slug
            site_branch.snapshot()
            site_branch.slug = 'conflict-slug'
            site_branch.save()

            # Update again to resolve conflict
            site_branch.snapshot()
            site_branch.slug = 'resolved-slug'
            site_branch.save()

        # Merge branch - should succeed (final state has no conflict)
        branch.merge(user=self.user, commit=True)

        # Verify main schema
        self.assertTrue(Site.objects.filter(id=site_main_id).exists())
        self.assertTrue(Site.objects.filter(id=site_branch_id).exists())

        site_main = Site.objects.get(id=site_main_id)
        self.assertEqual(site_main.slug, 'conflict-slug')

        site_branch = Site.objects.get(id=site_branch_id)
        self.assertEqual(site_branch.slug, 'resolved-slug')

        # Verify branch status
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify revert deleted the created object
        self.assertTrue(Site.objects.filter(id=site_main_id).exists())
        self.assertFalse(Site.objects.filter(id=site_branch_id).exists())

    def test_merge_circuit_termination_circular_dependency(self):
        """
        Test merge with Circuit and CircuitTermination circular dependency.

        This tests the scenario where:
        - Circuit.termination_a → CircuitTermination (nullable FK)
        - CircuitTermination.circuit → Circuit (required FK)
        """
        # Create provider and circuit type in main
        provider = Provider.objects.create(name='Provider 1', slug='provider-1')
        circuit_type = CircuitType.objects.create(name='Circuit Type 1', slug='circuit-type-1')
        site = Site.objects.create(name='Site 1', slug='site-1')

        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: create Circuit and CircuitTermination with circular dependency
        with activate_branch(branch), event_tracking(request):
            # Step 1: Create Circuit without termination_a (will be NULL initially)
            circuit = Circuit.objects.create(cid='TEST-001', provider=provider, type=circuit_type)
            circuit_id = circuit.id

            # Step 2: Create CircuitTermination pointing to the Circuit
            termination = CircuitTermination.objects.create(circuit=circuit, termination=site, term_side='A')
            termination_id = termination.id

            # Step 3: Update Circuit to set termination_a to the CircuitTermination
            # This creates the circular reference
            circuit.snapshot()
            circuit.termination_a = termination
            circuit.save()

        # Merge branch - should succeed without circular dependency issues
        branch.merge(user=self.user, commit=True)

        # Verify main schema - both objects should exist with correct relationships
        circuit = Circuit.objects.get(id=circuit_id)
        termination = CircuitTermination.objects.get(id=termination_id)

        self.assertEqual(circuit.cid, 'TEST-001')
        self.assertEqual(circuit.termination_a_id, termination_id)
        self.assertEqual(termination.circuit_id, circuit_id)

        # Verify branch status
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # Revert branch - should cleanly remove both objects
        branch.revert(user=self.user, commit=True)

        # Verify revert deleted both objects
        self.assertFalse(Circuit.objects.filter(id=circuit_id).exists())
        self.assertFalse(CircuitTermination.objects.filter(id=termination_id).exists())

    def test_merge_device_primary_ip_on_own_interface(self):
        """
        Regression test for GitHub issue #608.

        A Device whose primary_ip4 lives on one of its own newly-created interfaces forms a
        three-node CREATE cycle that the old two-node-only splitter could not break:

            Device    --primary_ip4 (nullable FK)--> IPAddress
            IPAddress --assigned_object (GFK)-------> Interface
            Interface --device (FK)-----------------> Device

        The generalised cycle breaker defers Device.primary_ip4, so the squash merge
        succeeds (Device created with primary_ip4 NULL, then Interface, then IP, then a
        follow-up UPDATE backfills primary_ip4).
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Site lives in main; the device topology is created entirely in the branch.
        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')

        branch = self._create_and_provision_branch()

        request2 = RequestFactory().get(reverse('home'))
        request2.id = uuid.uuid4()
        request2.user = self.user

        with activate_branch(branch), event_tracking(request2):
            device = Device.objects.create(
                name='Test Device',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
            )
            iface = Interface.objects.create(device=device, name='eth0', type='virtual')
            ip = IPAddress.objects.create(address='10.0.0.1/24')

            ip.snapshot()
            ip.assigned_object = iface
            ip.save()

            device.snapshot()
            device.primary_ip4 = ip
            device.save()

            device_id, iface_id, ip_id = device.id, iface.id, ip.id

        # Squash merge — previously raised "Cycle detected in dependency graph".
        branch.merge(user=self.user, commit=True)

        self.assertTrue(Device.objects.filter(id=device_id).exists())
        self.assertTrue(Interface.objects.filter(id=iface_id).exists())
        self.assertTrue(IPAddress.objects.filter(id=ip_id).exists())
        self.assertEqual(Device.objects.get(id=device_id).primary_ip4_id, ip_id)
        self.assertEqual(IPAddress.objects.get(id=ip_id).assigned_object_id, iface_id)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # Revert cleanly removes the whole topology.
        branch.revert(user=self.user, commit=True)
        self.assertFalse(Device.objects.filter(id=device_id).exists())
        self.assertFalse(Interface.objects.filter(id=iface_id).exists())
        self.assertFalse(IPAddress.objects.filter(id=ip_id).exists())

    def test_merge_and_revert_device_primary_ip_existing_in_main(self):
        """
        A new Device whose primary_ip4 is an IP from main, reassigned to the device's new interface, forms a
        cycle through an UPDATE:

            Device    (CREATE) --primary_ip4 (nullable FK)--> IPAddress
            IPAddress (UPDATE) --assigned_object (GFK)------> Interface
            Interface (CREATE) --device (FK)----------------> Device

        Device.primary_ip4 is deferred until after the IP's UPDATE, so revert clears it before unassigning the IP.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        ip = IPAddress.objects.create(address='10.0.0.1/24')
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            device = Device.objects.create(
                name='Test Device', site=site, device_type=self.device_type, role=self.device_role
            )
            iface = Interface.objects.create(device=device, name='eth0', type='virtual')
            branch_ip = IPAddress.objects.get(pk=ip.pk)
            branch_ip.snapshot()
            branch_ip.assigned_object = iface
            branch_ip.save()
            device.snapshot()
            device.primary_ip4 = branch_ip
            device.save()

        branch.merge(user=self.user, commit=True)

        ip.refresh_from_db()
        self.assertEqual(Device.objects.get(pk=device.pk).primary_ip4_id, ip.pk)
        self.assertEqual(ip.assigned_object_id, iface.pk)

        branch.revert(user=self.user, commit=True)

        ip.refresh_from_db()
        self.assertFalse(Device.objects.filter(pk=device.pk).exists())
        self.assertFalse(Interface.objects.filter(pk=iface.pk).exists())
        self.assertIsNone(ip.assigned_object_id)

    def test_merge_and_revert_new_virtual_chassis_master_update_without_snapshot(self):
        """
        A later UPDATE of the new master logged without a pre-change snapshot doesn't date its virtual_chassis
        to that change, so the reference set on CREATE is not deferred past the chassis' own UPDATE.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='VC')
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            with event_tracking(self._make_request()):
                device = Device.objects.create(
                    name='Device',
                    site=site,
                    device_type=self.device_type,
                    role=self.device_role,
                    virtual_chassis=VirtualChassis.objects.get(pk=vc.pk),
                    vc_position=1,
                )
            self._edit(vc, master=device)
            self._edit(device, comments='Edited')
            # Simulate a change logged without a pre-change snapshot
            updated = (
                ObjectChange.objects.using(branch.connection_name)
                .filter(action='update', changed_object_type=ContentType.objects.get_for_model(Device))
                .update(prechange_data=None)
            )
            self.assertEqual(updated, 1)

        branch.merge(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertEqual(vc.master_id, device.pk)
        self.assertEqual(Device.objects.get(pk=device.pk).virtual_chassis_id, vc.pk)

        branch.revert(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertIsNone(vc.master_id)
        self.assertFalse(Device.objects.filter(pk=device.pk).exists())

    def test_merge_and_revert_virtual_chassis_master_reassigned_without_snapshot(self):
        """
        An UPDATE logged without a pre-change snapshot undates the fields it sets, so the chassis' master moving to
        a new member isn't dated to an earlier, snapshotted change of master and the member's virtual_chassis isn't
        deferred past it.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='VC')
        existing = Device.objects.create(
            name='Existing',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
            virtual_chassis=vc,
            vc_position=1,
        )
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit(vc, master=existing)
            with event_tracking(self._make_request()):
                device = Device.objects.create(
                    name='Device', site=site, device_type=self.device_type, role=self.device_role
                )
            self._edit(device, virtual_chassis=VirtualChassis.objects.get(pk=vc.pk), vc_position=2)
            self._edit(vc, master=device)
            # Simulate the last change of master logged without a pre-change snapshot
            changes = ObjectChange.objects.using(branch.connection_name)
            last = changes.filter(
                action='update', changed_object_type=ContentType.objects.get_for_model(VirtualChassis)
            ).latest('time')
            changes.filter(pk=last.pk).update(prechange_data=None)

        branch.merge(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertEqual(vc.master_id, device.pk)
        self.assertEqual(Device.objects.get(pk=device.pk).virtual_chassis_id, vc.pk)

        branch.revert(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertIsNone(vc.master_id)
        self.assertFalse(Device.objects.filter(pk=device.pk).exists())

    def test_merge_and_revert_virtual_chassis_master_primary_ip_on_later_member(self):
        """
        A member which joins an existing virtual chassis after its master was designated stays a member on CREATE:
        the master's primary IP, on that member's interface, was set later still and is only valid given it.

            Member    (CREATE) --virtual_chassis (nullable FK)--> VirtualChassis
            VirtualChassis (UPDATE) --master (nullable FK)------> Master
            Master    (CREATE) --primary_ip4 (nullable FK)------> IPAddress
            IPAddress (CREATE) --assigned_object (GFK)----------> Interface
            Interface (CREATE) --device (FK)--------------------> Member
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='VC')
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            branch_vc = VirtualChassis.objects.get(pk=vc.pk)
            with event_tracking(self._make_request()):
                master, member = (
                    Device.objects.create(name=name, site=site, device_type=self.device_type, role=self.device_role)
                    for name in ('Master', 'Member')
                )
            self._edit(master, virtual_chassis=branch_vc, vc_position=1)
            self._edit(vc, master=master)
            self._edit(member, virtual_chassis=branch_vc, vc_position=2)
            with event_tracking(self._make_request()):
                iface = Interface.objects.create(device=member, name='eth0', type='virtual')
                ip = IPAddress.objects.create(address='10.0.0.1/24', assigned_object=iface)
            self._edit(master, primary_ip4=ip)

        branch.merge(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertEqual(vc.master_id, master.pk)
        self.assertEqual(Device.objects.get(pk=master.pk).primary_ip4_id, ip.pk)
        self.assertEqual(Device.objects.get(pk=member.pk).virtual_chassis_id, vc.pk)

        branch.revert(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertIsNone(vc.master_id)
        self.assertFalse(Device.objects.filter(pk__in=(master.pk, member.pk)).exists())
        self.assertFalse(IPAddress.objects.filter(pk=ip.pk).exists())

    def test_merge_device_dual_primary_ip4_and_ip6(self):
        """
        Variant of issue #608 where a Device has both primary_ip4 and primary_ip6 set to
        new IPs on its own interface. Two distinct nullable-FK edges (primary_ip4 and
        primary_ip6) must each be deferred to break the two interlocking cycles.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')

        branch = self._create_and_provision_branch()

        request2 = RequestFactory().get(reverse('home'))
        request2.id = uuid.uuid4()
        request2.user = self.user

        with activate_branch(branch), event_tracking(request2):
            device = Device.objects.create(
                name='Test Device',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
            )
            iface = Interface.objects.create(device=device, name='eth0', type='virtual')

            ip4 = IPAddress.objects.create(address='10.0.0.1/24')
            ip4.snapshot()
            ip4.assigned_object = iface
            ip4.save()

            ip6 = IPAddress.objects.create(address='2001:db8::1/64')
            ip6.snapshot()
            ip6.assigned_object = iface
            ip6.save()

            device.snapshot()
            device.primary_ip4 = ip4
            device.primary_ip6 = ip6
            device.save()

            device_id, iface_id = device.id, iface.id
            ip4_id, ip6_id = ip4.id, ip6.id

        branch.merge(user=self.user, commit=True)

        merged_device = Device.objects.get(id=device_id)
        self.assertEqual(merged_device.primary_ip4_id, ip4_id)
        self.assertEqual(merged_device.primary_ip6_id, ip6_id)
        self.assertEqual(IPAddress.objects.get(id=ip4_id).assigned_object_id, iface_id)
        self.assertEqual(IPAddress.objects.get(id=ip6_id).assigned_object_id, iface_id)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        branch.revert(user=self.user, commit=True)
        self.assertFalse(Device.objects.filter(id=device_id).exists())
        self.assertFalse(Interface.objects.filter(id=iface_id).exists())
        self.assertFalse(IPAddress.objects.filter(id__in=[ip4_id, ip6_id]).exists())

    def test_merge_multinode_cycle_via_virtual_chassis(self):
        """
        A longer, multi-node cycle spanning a virtual chassis. The VC master's primary IP
        lives on an interface of a *different* member device, producing a five-node cycle
        plus an interlocking two-node cycle:

            Device1   --primary_ip4 (nullable FK)----> IPAddress
            IPAddress --assigned_object (GFK)--------> Interface
            Interface --device (FK)------------------> Device2
            Device2   --virtual_chassis (nullable FK)-> VirtualChassis
            VirtualChassis --master (nullable FK)----> Device1
            Device1   --virtual_chassis (nullable FK)-> VirtualChassis  (2-node with master)

        The generalised breaker must defer multiple nullable FK edges to untangle all of
        the interlocking cycles before the topological sort runs.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')

        branch = self._create_and_provision_branch()

        request2 = RequestFactory().get(reverse('home'))
        request2.id = uuid.uuid4()
        request2.user = self.user

        with activate_branch(branch), event_tracking(request2):
            vc = VirtualChassis.objects.create(name='VC1')

            device1 = Device.objects.create(
                name='Device 1',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
            )
            device2 = Device.objects.create(
                name='Device 2',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
            )

            # The primary IP of device1 lives on an interface of device2.
            iface = Interface.objects.create(device=device2, name='eth0', type='virtual')
            ip = IPAddress.objects.create(address='10.0.0.1/24')
            ip.snapshot()
            ip.assigned_object = iface
            ip.save()

            device1.snapshot()
            device1.primary_ip4 = ip
            device1.virtual_chassis = vc
            device1.vc_position = 1
            device1.save()

            device2.snapshot()
            device2.virtual_chassis = vc
            device2.vc_position = 2
            device2.save()

            vc.snapshot()
            vc.master = device1
            vc.save()

            vc_id = vc.id
            device1_id, device2_id = device1.id, device2.id
            iface_id, ip_id = iface.id, ip.id

        branch.merge(user=self.user, commit=True)

        self.assertEqual(Device.objects.get(id=device1_id).primary_ip4_id, ip_id)
        self.assertEqual(Device.objects.get(id=device1_id).virtual_chassis_id, vc_id)
        self.assertEqual(Device.objects.get(id=device2_id).virtual_chassis_id, vc_id)
        self.assertEqual(VirtualChassis.objects.get(id=vc_id).master_id, device1_id)
        self.assertEqual(IPAddress.objects.get(id=ip_id).assigned_object_id, iface_id)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        branch.revert(user=self.user, commit=True)
        self.assertFalse(Device.objects.filter(id__in=[device1_id, device2_id]).exists())
        self.assertFalse(VirtualChassis.objects.filter(id=vc_id).exists())
        self.assertFalse(IPAddress.objects.filter(id=ip_id).exists())

    def test_merge_and_revert_delete_device_with_primary_mac_address(self):
        """
        Regression test for GitHub issue #668.

        Deleting a Device whose Interface carries a primary MAC address forms a two-node
        DELETE cycle:

            Interface  --primary_mac_address (nullable FK)--> MACAddress
            MACAddress --assigned_object (GFK)--------------> Interface

        The cycle breaker defers Interface.primary_mac_address, so the merge NULLs it
        before the deletes, and the reverted order restores the Interface without the
        reference and backfills it once the MACAddress exists again.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Build the topology in main so the branch inherits it.
        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')
            device = Device.objects.create(
                name='Test Device',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
            )
            iface = Interface.objects.create(device=device, name='eth0', type='virtual')
            mac = MACAddress.objects.create(mac_address='00:11:22:33:44:55', assigned_object=iface)
            iface.snapshot()
            iface.primary_mac_address = mac
            iface.save()

        device_id, iface_id, mac_id = device.id, iface.id, mac.id

        branch = self._create_and_provision_branch()

        request2 = RequestFactory().get(reverse('home'))
        request2.id = uuid.uuid4()
        request2.user = self.user

        # Delete only the device: Django cascades to the Interface, whose mac_addresses
        # GenericRelation cascades to the MACAddress, so the Interface's pre-change
        # snapshot still carries primary_mac_address.
        with activate_branch(branch), event_tracking(request2):
            Device.objects.get(id=device_id).delete()

        # Squash merge — previously raised "Cycle detected in dependency graph".
        branch.merge(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)
        self.assertFalse(Device.objects.filter(id=device_id).exists())
        self.assertFalse(Interface.objects.filter(id=iface_id).exists())
        self.assertFalse(MACAddress.objects.filter(id=mac_id).exists())

        # Revert restores the topology, primary MAC assignment included.
        branch.revert(user=self.user, commit=True)
        self.assertTrue(Device.objects.filter(id=device_id).exists())
        self.assertTrue(Interface.objects.filter(id=iface_id).exists())
        self.assertTrue(MACAddress.objects.filter(id=mac_id).exists())
        self.assertEqual(Interface.objects.get(id=iface_id).primary_mac_address_id, mac_id)
        self.assertEqual(MACAddress.objects.get(id=mac_id).assigned_object_id, iface_id)

    def test_merge_squash_multiple_field_changes(self):
        """
        Test that multiple changes to the same object are correctly squashed.
        Create a Site and make multiple modifications to various fields, then verify
        the final merged state reflects only the last change for each field.
        """
        # Create regions in main for testing
        region1 = Region.objects.create(name='Region 1', slug='region-1')
        region2 = Region.objects.create(name='Region 2', slug='region-2')
        region3 = Region.objects.create(name='Region 3', slug='region-3')

        # Create branch with squash strategy
        branch = self._create_and_provision_branch(name='Squash Test Branch')

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: create site and make multiple changes
        with activate_branch(branch), event_tracking(request):
            # Create the site
            site = Site.objects.create(
                name='Initial Site',
                slug='test-site',
                description='Initial description',
                physical_address='123 Initial St',
                latitude=10.0,
                longitude=20.0,
                region=region1,
            )
            site_id = site.id

            # First set of updates
            site.snapshot()
            site.name = 'Updated Site 1'
            site.latitude = 11.0
            site.save()

            # Second set of updates
            site.snapshot()
            site.name = 'Updated Site 2'
            site.longitude = 21.0
            site.region = region2
            site.save()

            # Third set of updates
            site.snapshot()
            site.description = 'Updated description'
            site.latitude = 12.5
            site.save()

            # Fourth set of updates
            site.snapshot()
            site.name = 'Final Site Name'
            site.physical_address = '789 Final Ave'
            site.longitude = 22.5
            site.region = region3
            site.save()

        # Verify multiple ObjectChanges were created
        site_ct = ContentType.objects.get_for_model(Site)
        changes = branch.get_unmerged_changes().filter(changed_object_type=site_ct, changed_object_id=site_id)
        # Should have 1 create + 4 updates = 5 changes
        self.assertEqual(changes.count(), 5)
        actions = [c.action for c in changes.order_by('time')]
        self.assertEqual(actions, ['create', 'update', 'update', 'update', 'update'])

        # Merge branch using squash strategy
        branch.merge(user=self.user, commit=True)

        # Verify site exists in main with final values from all changes
        self.assertTrue(Site.objects.filter(id=site_id).exists())
        merged_site = Site.objects.get(id=site_id)

        # Check that final values are correct
        self.assertEqual(merged_site.name, 'Final Site Name')  # Changed 3 times
        self.assertEqual(merged_site.slug, 'test-site')  # Never changed
        self.assertEqual(merged_site.description, 'Updated description')  # Changed once in 3rd update
        self.assertEqual(merged_site.physical_address, '789 Final Ave')  # Changed in 4th update
        self.assertEqual(merged_site.latitude, 12.5)  # Changed twice: 10.0 -> 11.0 -> 12.5
        self.assertEqual(merged_site.longitude, 22.5)  # Changed twice: 20.0 -> 21.0 -> 22.5
        self.assertEqual(merged_site.region_id, region3.id)  # Changed twice: region1 -> region2 -> region3

        # Verify branch status
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

    def test_merge_gfk_reference_to_new_object(self):
        """
        Test that squash merge correctly orders the creation of an IPAddress assigned to
        a new Interface (via GenericForeignKey) so that the Interface is created before
        the IPAddress. Regression test for GitHub issue #448.
        """
        # Create the site and device prerequisites in main
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')
            device = Device.objects.create(
                name='Test Device',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
            )

        # Create branch
        branch = self._create_and_provision_branch()

        request2 = RequestFactory().get(reverse('home'))
        request2.id = uuid.uuid4()
        request2.user = self.user

        # In branch: create IP address, then create interface, then assign IP to interface
        with activate_branch(branch), event_tracking(request2):
            # Step 1: Create IP address (unassigned initially)
            ip = IPAddress.objects.create(address='10.0.0.1/24')
            ip_id = ip.id

            # Step 2: Create a new virtual interface on the device
            iface = Interface.objects.create(
                device=device,
                name='eth0',
                type='virtual',
            )
            iface_id = iface.id

            # Step 3: Assign the IP address to the interface (GenericForeignKey)
            ip.snapshot()
            ip.assigned_object = iface
            ip.save()

        # Merge branch - should succeed without ValidationError
        branch.merge(user=self.user, commit=True)

        # Verify both objects exist in main with correct relationship
        self.assertTrue(Interface.objects.filter(id=iface_id).exists())
        self.assertTrue(IPAddress.objects.filter(id=ip_id).exists())
        merged_ip = IPAddress.objects.get(id=ip_id)
        self.assertEqual(merged_ip.assigned_object_id, iface_id)
        self.assertEqual(merged_ip.assigned_object_type, ContentType.objects.get_for_model(Interface))

        # Verify branch status
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify both objects are removed
        self.assertFalse(Interface.objects.filter(id=iface_id).exists())
        self.assertFalse(IPAddress.objects.filter(id=ip_id).exists())

    def test_merge_gfk_interface_updated_after_ip_assignment(self):
        """
        Regression test for GitHub issue #467.

        ObjectChange serializes the ContentType FK as 'assigned_object_type_id' (with
        the _id suffix), not 'assigned_object_type'. Without the fix, _get_fk_references
        returns nothing for GFK fields and the dependency is never added to the graph.

        The bug is triggered when Interface.last_change.time > IPAddress.last_change.time,
        so the default time-based ordering puts IPAddress before Interface. The fix
        detects the GFK dependency and forces Interface to be created first.

        Sequence:
          T1: Create IPAddress (unassigned)
          T2: Create Interface
          T3: Update IPAddress  → assign GFK to Interface   (IP.last_change = T3)
          T4: Update Interface  → any field change           (Interface.last_change = T4 > T3)

        Without the fix: both are CREATEs; Interface (T4) sorts after IPAddress (T3) → ValidationError.
        With the fix: GFK dependency detected → Interface forced before IPAddress → success.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site-gfk467')
            device = Device.objects.create(
                name='Test Device',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
            )

        branch = self._create_and_provision_branch()

        request2 = RequestFactory().get(reverse('home'))
        request2.id = uuid.uuid4()
        request2.user = self.user

        with activate_branch(branch), event_tracking(request2):
            # T1: Create IPAddress unassigned
            ip = IPAddress.objects.create(address='10.0.0.3/24')
            ip_id = ip.id

            # T2: Create Interface
            iface = Interface.objects.create(device=device, name='eth0', type='virtual')
            iface_id = iface.id

            # T3: Update IPAddress → assign GFK to Interface (IP.last_change = T3)
            ip.snapshot()
            ip.assigned_object = iface
            ip.save()

            # T4: Update Interface → makes Interface.last_change = T4 > T3
            # Without the GFK dependency fix, Interface (T4) sorts AFTER IPAddress (T3),
            # causing a ValidationError when the merge tries to apply IPAddress first.
            iface.snapshot()
            iface.description = 'updated after ip assignment'
            iface.save()

        branch.merge(user=self.user, commit=True)

        self.assertTrue(Interface.objects.filter(id=iface_id).exists())
        self.assertTrue(IPAddress.objects.filter(id=ip_id).exists())
        merged_ip = IPAddress.objects.get(id=ip_id)
        self.assertEqual(merged_ip.assigned_object_id, iface_id)
        self.assertEqual(merged_ip.assigned_object_type, ContentType.objects.get_for_model(Interface))

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        branch.revert(user=self.user, commit=True)

        self.assertFalse(Interface.objects.filter(id=iface_id).exists())
        self.assertFalse(IPAddress.objects.filter(id=ip_id).exists())

    def test_merge_and_revert_update_on_object_deleted_in_main(self):
        """
        Test that squash merge and revert skip an UPDATE for an object that was deleted in main
        and synced into the branch.

        Scenario:
        1. Create site in main
        2. Create branch
        3. Modify site in branch
        4. Delete site in main
        5. Sync branch (applies main's DELETE to branch schema, no ObjectChange recorded)
        6. Squash merge — branch ObjectChanges only contain the UPDATE; object is gone from main.
           The UPDATE should be skipped rather than raising DoesNotExist.
        7. Revert — same: the UPDATE should be skipped.
        """
        # Create site in main
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            site_id = site.id

        # Create branch
        branch = self._create_and_provision_branch()

        # Modify site in branch
        request2 = RequestFactory().get(reverse('home'))
        request2.id = uuid.uuid4()
        request2.user = self.user

        with activate_branch(branch), event_tracking(request2):
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.description = 'Modified in branch'
            site.save()

        # Delete site in main
        request3 = RequestFactory().get(reverse('home'))
        request3.id = uuid.uuid4()
        request3.user = self.user

        with event_tracking(request3):
            Site.objects.get(id=site_id).delete()

        self.assertFalse(Site.objects.filter(id=site_id).exists())

        # Sync branch — applies the main DELETE to the branch schema
        branch.sync(user=self.user, commit=True)

        # Branch ObjectChanges only contain the original UPDATE (sync doesn't record changes)
        self.assertEqual(branch.get_unmerged_changes().count(), 1)
        self.assertEqual(branch.get_unmerged_changes().first().action, 'update')

        # Merge should succeed: the UPDATE is skipped because the object no longer exists in main
        branch.merge(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        # Revert should also succeed: again the UPDATE is skipped
        branch.revert(user=self.user, commit=True)

        self.assertFalse(Site.objects.filter(id=site_id).exists())

    def test_merge_after_sync_cascade_delete_of_branch_only_object(self):
        """
        Test that squash merge succeeds when a branch-only object was cascade-deleted during sync.

        Scenario (refs: #478):
          1. Create Site s1 in main
          2. Create branch
          3. In branch: create Location l1 with site=s1
          4. In main: delete s1 (CASCADE to l1)
          5. Sync: s1 deletion applied to branch; l1 cascade-deleted from branch schema;
                   a synthetic DELETE ObjectChange is recorded for l1.
          6. Merge: should succeed — CREATE + DELETE collapses to SKIP.
          7. Verify l1 does NOT exist in main (it was never created there).
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Create site in main before branch provisioning
        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
        site_id = site.id

        branch = self._create_and_provision_branch()

        # In branch: create a location referencing s1
        with activate_branch(branch), event_tracking(request):
            location = Location.objects.create(
                name='Location 1',
                slug='location-1',
                site=Site.objects.get(id=site_id),
                status='active',
            )
            location_id = location.id

        self._assert_object_changes(branch, Location, location_id, 1, ['create'])

        # In main: delete s1 (cascades to l1 in the branch schema during sync)
        with event_tracking(request):
            Site.objects.get(id=site_id).delete()

        # Sync: applies s1 deletion; l1 is cascade-deleted from the branch schema
        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertFalse(Location.objects.filter(id=location_id).exists())

        # A synthetic DELETE ObjectChange was recorded for l1 during sync
        self._assert_object_changes(branch, Location, location_id, 2, ['create', 'delete'])

        # Merge should succeed — CREATE + DELETE collapses to SKIP
        branch.merge(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # l1 was never created in main
        self.assertFalse(Location.objects.filter(id=location_id).exists())

        # Revert should succeed — nothing was applied to main for l1
        branch.revert(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)
        self.assertFalse(Location.objects.filter(id=location_id).exists())

    def test_merge_after_sync_cascade_delete_of_branch_modified_object(self):
        """
        Test that squash merge succeeds when a branch-only object was created, modified,
        then cascade-deleted during sync.

        Scenario (refs: #478):
          1. Create Site s1 in main
          2. Create branch
          3. In branch: create Location l1 with site=s1, then update its description
          4. In main: delete s1 (CASCADE to l1)
          5. Sync: l1 cascade-deleted from branch; a synthetic DELETE ObjectChange is recorded.
          6. Merge: should succeed — CREATE + UPDATE + DELETE collapses to SKIP.
          7. Verify l1 does NOT exist in main.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
        site_id = site.id

        branch = self._create_and_provision_branch()

        # In branch: create l1, then update it
        with activate_branch(branch), event_tracking(request):
            location = Location.objects.create(
                name='Location 1',
                slug='location-1',
                site=Site.objects.get(id=site_id),
                status='active',
            )
            location_id = location.id

            location = Location.objects.get(id=location_id)
            location.snapshot()
            location.description = 'Updated in branch'
            location.save()

        self._assert_object_changes(branch, Location, location_id, 2, ['create', 'update'])

        # In main: delete s1 (cascades to l1 during sync)
        with event_tracking(request):
            Site.objects.get(id=site_id).delete()

        # Sync: l1 cascade-deleted from branch; a synthetic DELETE is added to the log
        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertFalse(Location.objects.filter(id=location_id).exists())

        self._assert_object_changes(branch, Location, location_id, 3, ['create', 'update', 'delete'])

        # Merge should succeed — CREATE + UPDATE + DELETE collapses to SKIP
        branch.merge(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # l1 was never created in main
        self.assertFalse(Location.objects.filter(id=location_id).exists())

        # Revert should succeed — nothing was applied to main for l1
        branch.revert(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)
        self.assertFalse(Location.objects.filter(id=location_id).exists())

    def test_merge_squash_collapse_update_then_delete(self):
        """
        A branch that updates an existing object then deletes it must collapse
        to a single DELETE in the squashed output. The intermediate UPDATE
        state must never land in main — without proper collapse, the row
        would briefly take the updated form before being deleted, which a
        downstream signal handler could observe and act on.

        CREATE+DELETE→SKIP and CREATE+UPDATE+DELETE→SKIP are already covered
        by test_merge_after_sync_cascade_delete_of_branch_only_object and
        test_merge_after_sync_cascade_delete_of_branch_modified_object;
        this fills the remaining UPDATE+DELETE→DELETE transition.
        """
        # Site exists in main BEFORE provisioning so the branch inherits it
        with event_tracking(self._make_request()):
            site = Site.objects.create(name='Doomed Site', slug='doomed-site', description='Original')
        site_id = site.id

        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            s = Site.objects.get(id=site_id)
            s.snapshot()
            s.description = 'Intermediate'
            s.save()

            Site.objects.get(id=site_id).delete()

        self._assert_object_changes(branch, Site, site_id, 2, ['update', 'delete'])

        branch.merge(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)
        self.assertFalse(
            Site.objects.filter(id=site_id).exists(),
            msg='UPDATE+DELETE must collapse to a single DELETE; main row remains',
        )
