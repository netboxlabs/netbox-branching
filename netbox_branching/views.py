from collections import defaultdict

from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Count, Min, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from core.choices import JobStatusChoices, ObjectChangeActionChoices
from core.filtersets import ObjectChangeFilterSet
from core.models import ObjectChange
from extras.ui.panels import CustomFieldsPanel, TagsPanel
from netbox.plugins import get_plugin_config
from netbox.ui import layout
from netbox.ui.breadcrumbs import Breadcrumb
from netbox.ui.panels import CommentsPanel, PluginContentPanel
from netbox.views import generic
from netbox.views.generic.base import BaseMultiObjectView
from utilities.views import GetReturnURLMixin, ViewTab, register_model_view

from . import filtersets, forms, tables
from .choices import BranchStatusChoices
from .constants import CONFLICTS_PREVIEW_LIMIT, QUERY_PARAM
from .error_report import get_entry_message, get_merge_recommendations
from .jobs import MergeBranchJob, MigrateBranchJob, ProvisionBranchJob, RevertBranchJob, SyncBranchJob
from .models import Branch, ChangeDiff
from .object_actions import BulkMigrate
from .ui import panels
from .utilities import get_branches_for_user, is_job_abandoned, resolve_changes_summary

#
# Branches
#

BRANCH_JOB_NAMES = tuple(
    cls.Meta.name for cls in (ProvisionBranchJob, SyncBranchJob, MergeBranchJob, RevertBranchJob, MigrateBranchJob)
)


# Session key holding the pks of jobs the user enqueued whose outcome has not been reported yet
TRACKED_JOBS_SESSION_KEY = 'netbox_branching_tracked_jobs'


def _is_job_active(job):
    grace_period = get_plugin_config('netbox_branching', 'stuck_job_grace_period') or 0
    return not is_job_abandoned(job, grace_period)


def _get_active_job(branch):
    """
    Return the branch's most recent operation job if it is still pending or running, else None.
    """
    job = branch.jobs.filter(name__in=BRANCH_JOB_NAMES).order_by('created').last()
    if job is None or not _is_job_active(job):
        return None
    return job


def _track_job(request, job):
    """
    Remember a job the user just enqueued so its outcome is reported even if it ends before the branch page loads.
    """
    tracked = request.session.get(TRACKED_JOBS_SESSION_KEY, [])
    request.session[TRACKED_JOBS_SESSION_KEY] = [*tracked, job.pk]


def _untrack_job(request, job):
    tracked = request.session.get(TRACKED_JOBS_SESSION_KEY, [])
    if job.pk in tracked:
        request.session[TRACKED_JOBS_SESSION_KEY] = [pk for pk in tracked if pk != job.pk]


def _report_job_outcome(request, branch, job):
    """
    Flash the outcome of a finished branch job.
    """
    _untrack_job(request, job)
    context = {'url': job.get_absolute_url(), 'name': job.name, 'branch': branch}
    if job.status == JobStatusChoices.STATUS_COMPLETED:
        if (job.data or {}).get('dry_run'):
            message = _('<a href="{url}">{name}</a> dry run for {branch} completed; no changes were committed.')
        else:
            message = _('<a href="{url}">{name}</a> job for {branch} completed successfully.')
        messages.success(request, format_html(message, **context))
    elif job.status in (JobStatusChoices.STATUS_ERRORED, JobStatusChoices.STATUS_FAILED):
        messages.error(
            request,
            format_html(
                _('<a href="{url}">{name}</a> job for {branch} failed: {error}'),
                error=job.error or job.get_status_display(),
                **context,
            ),
        )


def _report_tracked_jobs(request, branch):
    """
    Report any finished jobs the user enqueued on this branch which the status poll never saw end.
    """
    tracked = request.session.get(TRACKED_JOBS_SESSION_KEY)
    if not tracked:
        return
    for job in branch.jobs.filter(name__in=BRANCH_JOB_NAMES, pk__in=tracked).order_by('created'):
        if not _is_job_active(job):
            _report_job_outcome(request, branch, job)


class BranchListView(generic.ObjectListView):
    queryset = Branch.objects.annotate(
        # Annotate the number of associated ChangeDiffs with conflicts
        conflicts=Count('changediff', filter=Q(changediff__conflicts__isnull=False))
    ).order_by('name')
    filterset = filtersets.BranchFilterSet
    filterset_form = forms.BranchFilterForm
    table = tables.BranchTable
    actions = (*generic.ObjectListView.actions, BulkMigrate)


@register_model_view(Branch)
class BranchView(generic.ObjectView):
    queryset = Branch.objects.all()
    layout = layout.Layout(
        layout.Row(
            layout.Column(
                panels.BranchPanel(),
                CustomFieldsPanel(),
                TagsPanel(),
                CommentsPanel(),
                PluginContentPanel('left_page'),
            ),
            layout.Column(
                panels.BranchEventHistoryPanel(),
                PluginContentPanel('right_page'),
            ),
        ),
        layout.Row(
            layout.Column(panels.BranchChangeStatsPanel(ObjectChangeActionChoices.ACTION_CREATE), width=4),
            layout.Column(panels.BranchChangeStatsPanel(ObjectChangeActionChoices.ACTION_UPDATE), width=4),
            layout.Column(panels.BranchChangeStatsPanel(ObjectChangeActionChoices.ACTION_DELETE), width=4),
        ),
        layout.Row(
            layout.Column(PluginContentPanel('full_width_page')),
        ),
    )

    def get_extra_context(self, request, instance):
        if instance.ready or instance.merged:
            last_job = instance.jobs.order_by('created').last()
            last_merge_job = instance.jobs.filter(name=MergeBranchJob.Meta.name).order_by('created').last()
        else:
            last_job = None
            last_merge_job = None

        # Surface a branch left in a transitional status by a job which is no longer running (#622)
        stuck_job, is_stuck = instance.check_stuck()
        recovery_status = BranchStatusChoices.RECOVERY_STATUS.get(instance.status)

        active_job = None if is_stuck else _get_active_job(instance)
        if active_job is None:
            _report_tracked_jobs(request, instance)

        return {
            'active_job': active_job,
            'is_stuck': is_stuck,
            'stuck_job': stuck_job,
            'recovery_status': recovery_status,
            'recovery_status_display': dict(BranchStatusChoices).get(recovery_status, recovery_status),
            'recovery_description': BranchStatusChoices.RECOVERY_DESCRIPTIONS.get(instance.status),
            'last_job': last_job,
            'last_job_errored': last_job is not None and last_job.status == JobStatusChoices.STATUS_ERRORED,
            'last_merge_job': last_merge_job,
            'last_merge_job_errored': (
                last_merge_job is not None
                and last_merge_job == last_job
                and last_merge_job.status == JobStatusChoices.STATUS_ERRORED
            ),
        }


@register_model_view(Branch, 'job-status')
class BranchJobStatusView(generic.ObjectView):
    """
    HTMX fragment polled by the branch view while a branch job runs. Once the job finishes, its
    outcome is flashed as a message and the page is refreshed to reflect the branch's new state.
    """

    queryset = Branch.objects.all()
    template_name = 'netbox_branching/inc/branch_job_status.html'

    def get(self, request, **kwargs):
        branch = get_object_or_404(self.queryset, **kwargs)
        job_id = request.GET.get('job', '')
        job = branch.jobs.filter(name__in=BRANCH_JOB_NAMES, pk=job_id).first() if job_id.isdigit() else None
        if job is not None and _is_job_active(job):
            return render(request, self.template_name, {'object': branch, 'active_job': job})
        if job is not None:
            _report_job_outcome(request, branch, job)
        return HttpResponse(headers={'HX-Refresh': 'true'})


@register_model_view(Branch, 'edit')
class BranchEditView(generic.ObjectEditView):
    queryset = Branch.objects.all()
    form = forms.BranchForm

    def alter_object(self, obj, request, url_args, url_kwargs):
        if not obj.pk:
            obj.owner = request.user
        return obj


@register_model_view(Branch, 'delete')
class BranchDeleteView(generic.ObjectDeleteView):
    queryset = Branch.objects.all()
    default_return_url = 'plugins:netbox_branching:branch_list'


def _get_diff_count(obj):
    return ChangeDiff.objects.filter(branch=obj).count()


@register_model_view(Branch, 'diff')
class BranchDiffView(generic.ObjectChildrenView):
    queryset = Branch.objects.all()
    child_model = ChangeDiff
    filterset = filtersets.ChangeDiffFilterSet
    table = tables.ChangeDiffTable
    actions = {}
    tab = ViewTab(label=_('Diff'), badge=_get_diff_count, permission='netbox_branching.view_branch')

    def get_children(self, request, parent):
        return ChangeDiff.objects.filter(branch=parent)


class GroupedChangesViewMixin:
    """
    Mixin for branch "Changes" views (Behind / Ahead / Merged). Groups ObjectChange rows
    by (request_id, changed_object_type) for the default listing; falls back to the flat
    ChangesTable when `request_id` is present in the query string (drill-down from either
    the Request ID link or a Created/Updated/Deleted count link).
    """

    table = tables.ChangesGroupedTable
    flat_table = tables.ChangesTable

    @staticmethod
    def _is_drilldown(request):
        return 'request_id' in request.GET

    @staticmethod
    def _aggregate(qs):
        groups = list(
            qs.values('request_id', 'changed_object_type_id', 'user_name')
            .annotate(
                time=Min('time'),
                creates=Count('pk', filter=Q(action=ObjectChangeActionChoices.ACTION_CREATE)),
                updates=Count('pk', filter=Q(action=ObjectChangeActionChoices.ACTION_UPDATE)),
                deletes=Count('pk', filter=Q(action=ObjectChangeActionChoices.ACTION_DELETE)),
            )
            .order_by('time')
        )
        ct_ids = {g['changed_object_type_id'] for g in groups if g['changed_object_type_id']}
        cts = {ct.id: ct for ct in ContentType.objects.filter(id__in=ct_ids)}
        for g in groups:
            g['changed_object_type'] = cts.get(g['changed_object_type_id'])
        return groups

    def prep_table_data(self, request, queryset, parent):
        self.branch = parent
        if self._is_drilldown(request):
            return queryset
        return self._aggregate(queryset)

    def get_table(self, data, request, bulk_actions=True):
        if self._is_drilldown(request):
            self.table = self.flat_table
        table = super().get_table(data, request, bulk_actions)
        table.branch = self.branch
        return table


@register_model_view(Branch, 'changes-behind')
class BranchChangesBehindView(GroupedChangesViewMixin, generic.ObjectChildrenView):
    queryset = Branch.objects.all()
    child_model = ObjectChange
    filterset = ObjectChangeFilterSet
    actions = {}
    tab = ViewTab(
        label=_('Changes Behind'),
        badge=lambda obj: obj.get_unsynced_changes().count(),
        permission='netbox_branching.view_branch',
    )

    def get_children(self, request, parent):
        return parent.get_unsynced_changes().order_by('time')


@register_model_view(Branch, 'changes-ahead')
class BranchChangesAheadView(GroupedChangesViewMixin, generic.ObjectChildrenView):
    queryset = Branch.objects.all()
    child_model = ObjectChange
    filterset = ObjectChangeFilterSet
    actions = {}
    tab = ViewTab(
        label=_('Changes Ahead'),
        badge=lambda obj: obj.get_unmerged_changes().count(),
        permission='netbox_branching.view_branch',
    )

    def get_children(self, request, parent):
        return parent.get_unmerged_changes().order_by('time')


def _get_last_merge_job(branch):
    return branch.jobs.filter(name=MergeBranchJob.Meta.name).order_by('created').last()


def _get_merge_failure_count(branch):
    job = _get_last_merge_job(branch)
    return len(job.data.get('report', [])) if job and job.data else 0


@register_model_view(Branch, 'job-report')
class BranchJobReportView(generic.ObjectView):
    queryset = Branch.objects.all()
    template_name = 'netbox_branching/branch_job_report.html'
    actions = ()
    tab = ViewTab(
        label=_('Merge Report'),
        badge=_get_merge_failure_count,
        permission='netbox_branching.view_branch',
        hide_if_empty=True,
    )
    layout = layout.Layout(
        layout.Row(layout.Column(panels.MergeReportSummaryPanel())),
        layout.Row(layout.Column(panels.MergeReportFailuresPanel())),
        layout.Row(layout.Column(panels.MergeReportRecommendationsPanel())),
        layout.Row(layout.Column(panels.MergeReportLogPanel())),
    )

    def _build_report_entries(self, instance, last_job, merge_strategy):
        """Resolve each raw report entry into a display-ready dict with message, recommendations, and object info."""
        entries = []
        for entry in last_job.data.get('report', []):
            object_url = None
            object_str = None
            ct_id = entry.get('content_type_id')
            obj_id = entry.get('object_id')
            if ct_id and obj_id:
                try:
                    ct = ContentType.objects.get_for_id(ct_id)
                    try:
                        obj = ct.get_object_for_this_type(pk=obj_id)
                    except ObjectDoesNotExist:
                        # Object may only exist in the branch schema (e.g. created in branch, conflicts on merge)
                        obj = ct.model_class()._default_manager.using(instance.connection_name).get(pk=obj_id)
                    if hasattr(obj, 'get_absolute_url'):
                        object_url = f'{obj.get_absolute_url()}?{QUERY_PARAM}={instance.schema_id}'
                    object_str = str(obj)
                    if entry.get('value') is None and (field := entry.get('field')):
                        value = getattr(obj, field, None)
                    else:
                        value = entry.get('value')
                except (ContentType.DoesNotExist, ObjectDoesNotExist):
                    object_str = f'#{obj_id}'
                    value = entry.get('value')
            else:
                value = entry.get('value')
            entries.append(
                {
                    **entry,
                    'value': value,
                    'message': get_entry_message(entry),
                    'recommendations': get_merge_recommendations(entry, merge_strategy=merge_strategy),
                    'object_url': object_url,
                    'object_str': object_str,
                }
            )
        return entries

    def get_extra_context(self, request, instance):
        last_job = _get_last_merge_job(instance)
        job_data = last_job.data if last_job and last_job.data else {}
        merge_strategy = job_data.get('merge_strategy')
        report_entries = self._build_report_entries(instance, last_job, merge_strategy) if last_job and job_data else []
        stored = job_data.get('changes_summary')
        changes_summary = resolve_changes_summary(stored) if stored else None
        has_unsynced_changes = bool(job_data.get('has_unsynced_changes', False))
        return {
            'last_job': last_job,
            'merge_strategy': merge_strategy,
            'report_entries': report_entries,
            'changes_summary': changes_summary,
            'has_unsynced_changes': has_unsynced_changes,
        }


def _get_change_count(obj):
    return obj.get_unmerged_changes().count()


@register_model_view(Branch, 'changes-merged')
class BranchChangesMergedView(GroupedChangesViewMixin, generic.ObjectChildrenView):
    queryset = Branch.objects.all()
    child_model = ObjectChange
    filterset = ObjectChangeFilterSet
    actions = {}
    tab = ViewTab(
        label=_('Changes Merged'),
        badge=lambda obj: obj.get_merged_changes().count(),
        permission='netbox_branching.view_branch',
        hide_if_empty=True,
    )

    def get_children(self, request, parent):
        return parent.get_merged_changes().order_by('time')


class BaseBranchActionView(generic.ObjectView):
    """
    Base view for syncing or merging a Branch.
    """

    queryset = Branch.objects.all()
    form = None  # Must be set by derived classes
    template_name = 'netbox_branching/branch_action.html'
    action = None
    valid_states = (BranchStatusChoices.READY,)

    def get_required_permission(self):
        return f'netbox_branching.{self.action}_branch'

    @staticmethod
    def _get_conflicts_table(branch):
        # Render a bounded preview; the full list is available on the paginated Diff tab
        conflicts = ChangeDiff.objects.filter(branch=branch, conflicts__isnull=False)
        rows = list(conflicts[:CONFLICTS_PREVIEW_LIMIT])
        count = conflicts.count() if len(rows) == CONFLICTS_PREVIEW_LIMIT else len(rows)
        return tables.ChangeDiffTable(rows, orderable=False), count

    @staticmethod
    def _get_changes_summary(changes_qs):
        """
        Compute a deduplicated summary of creates, updates, and deletes from a changes queryset.
        Rules:
          - create + update = create
          - anything + delete = delete
        Returns dict with 'creates', 'updates', 'deletes' (each {ContentType: count}) and totals.
        """
        # Collapse changes to one row per object in the database
        objects = (
            changes_qs.order_by()
            .values('changed_object_type_id', 'changed_object_id')
            .annotate(
                deleted=Count('pk', filter=Q(action=ObjectChangeActionChoices.ACTION_DELETE)),
                created=Count('pk', filter=Q(action=ObjectChangeActionChoices.ACTION_CREATE)),
            )
            .values_list('changed_object_type_id', 'deleted', 'created')
        )

        creates = defaultdict(int)
        updates = defaultdict(int)
        deletes = defaultdict(int)

        for ct_id, deleted, created in objects:
            if deleted:
                deletes[ct_id] += 1
            elif created:
                creates[ct_id] += 1
            else:
                updates[ct_id] += 1

        def resolve(counts_dict):
            ct_map = {ct.pk: ct for ct in ContentType.objects.filter(pk__in=counts_dict)}
            return dict(
                sorted(
                    {ct_map[ct_id]: count for ct_id, count in counts_dict.items()}.items(),
                    key=lambda item: item[0].model,
                )
            )

        return {
            'creates': resolve(creates),
            'creates_total': sum(creates.values()),
            'updates': resolve(updates),
            'updates_total': sum(updates.values()),
            'deletes': resolve(deletes),
            'deletes_total': sum(deletes.values()),
        }

    def get_action_summary(self, branch):
        return None

    def do_action(self, branch, request, form):
        raise NotImplementedError(f'{self.__class__} must implement action() method.')

    def _build_context(self, branch, form, action_permitted):
        conflicts_table, conflicts_count = self._get_conflicts_table(branch)
        return {
            'branch': branch,
            'action': _('%s Branch') % self.action.title(),
            'action_name': self.action,
            'form': form,
            'action_permitted': action_permitted,
            'conflicts_table': conflicts_table,
            'conflicts_count': conflicts_count,
            'conflicts_hidden': conflicts_count - len(conflicts_table.rows),
            'changes_summary': self.get_action_summary(branch),
        }

    def get(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        action_permitted = getattr(branch, f'can_{self.action}')
        form = self.form(branch, allow_commit=action_permitted)

        return render(request, self.template_name, self._build_context(branch, form, action_permitted))

    def post(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        action_permitted = getattr(branch, f'can_{self.action}')
        form = self.form(branch, request.POST, allow_commit=action_permitted)

        if branch.status not in self.valid_states:
            messages.error(
                request,
                _('The branch must be in one of the following states to perform this action: {valid_states}').format(
                    valid_states=', '.join(self.valid_states)
                ),
            )
        elif form.is_valid():
            return self.do_action(branch, request, form)

        return render(request, self.template_name, self._build_context(branch, form, action_permitted))


@register_model_view(Branch, 'sync')
class BranchSyncView(BaseBranchActionView):
    action = 'sync'
    form = forms.BranchSyncForm

    def get_action_summary(self, branch):
        return self._get_changes_summary(branch.get_unsynced_changes())

    def do_action(self, branch, request, form):
        # Enqueue a background job to sync the Branch
        job = SyncBranchJob.enqueue(instance=branch, user=request.user, commit=form.cleaned_data['commit'])
        _track_job(request, job)
        messages.success(request, _('Syncing of branch {branch} in progress').format(branch=branch))

        return redirect(branch.get_absolute_url())


@register_model_view(Branch, 'merge')
class BranchMergeView(BaseBranchActionView):
    action = 'merge'
    form = forms.BranchMergeForm

    def get_action_summary(self, branch):
        return self._get_changes_summary(branch.get_unmerged_changes())

    def do_action(self, branch, request, form):
        # Save the merge_strategy setting to the branch
        branch.merge_strategy = form.cleaned_data.get('merge_strategy')
        branch.save()

        # Enqueue a background job to merge the Branch
        job = MergeBranchJob.enqueue(instance=branch, user=request.user, commit=form.cleaned_data['commit'])
        _track_job(request, job)
        messages.success(request, _('Merging of branch {branch} in progress').format(branch=branch))

        return redirect(branch.get_absolute_url())


@register_model_view(Branch, 'revert')
class BranchRevertView(BaseBranchActionView):
    action = 'revert'
    form = forms.BranchRevertForm
    valid_states = (BranchStatusChoices.MERGED,)

    def do_action(self, branch, request, form):
        # Enqueue a background job to revert the Branch
        job = RevertBranchJob.enqueue(instance=branch, user=request.user, commit=form.cleaned_data['commit'])
        _track_job(request, job)
        messages.success(request, _('Reverting branch {branch}').format(branch=branch))

        return redirect(branch.get_absolute_url())


@register_model_view(Branch, 'archive')
class BranchArchiveView(generic.ObjectView):
    """
    Archive a merged Branch, deleting its database schema but retaining the Branch object.
    """

    queryset = Branch.objects.all()
    template_name = 'netbox_branching/branch_archive.html'

    def get_required_permission(self):
        return 'netbox_branching.archive_branch'

    @staticmethod
    def _validate(request, branch):
        if branch.status != BranchStatusChoices.MERGED:
            messages.error(request, _('Only merged branches can be archived.'))
            return redirect(branch.get_absolute_url())
        if not branch.can_revert:
            messages.error(request, _('Reverting this branch is disallowed per policy.'))
            return redirect(branch.get_absolute_url())
        return None

    def get(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        if response := self._validate(request, branch):
            return response
        form = forms.ConfirmationForm()

        return render(
            request,
            self.template_name,
            {
                'branch': branch,
                'form': form,
            },
        )

    def post(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        if response := self._validate(request, branch):
            return response
        form = forms.ConfirmationForm(request.POST)

        if form.is_valid():
            branch.archive(user=request.user)

            messages.success(request, _('Branch {branch} has been archived.').format(branch=branch))
            return redirect(branch.get_absolute_url())

        return render(
            request,
            self.template_name,
            {
                'branch': branch,
                'form': form,
            },
        )


@register_model_view(Branch, 'migrate')
class BranchMigrateView(generic.ObjectView):
    queryset = Branch.objects.all()
    form = forms.MigrateBranchForm
    template_name = 'netbox_branching/branch_migrate.html'

    def get_required_permission(self):
        return 'netbox_branching.migrate_branch'

    def get(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        action_permitted = branch.can_migrate
        form = self.form()

        return render(
            request,
            self.template_name,
            {
                'branch': branch,
                'form': form,
                'action_permitted': action_permitted,
            },
        )

    def post(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        action_permitted = branch.can_migrate
        form = self.form(request.POST)

        if branch.status != BranchStatusChoices.PENDING_MIGRATIONS:
            messages.error(request, _('The branch is not ready to be migrated.'))
        elif form.is_valid():
            # Enqueue a background job to migrate the Branch
            job = MigrateBranchJob.enqueue(instance=branch, user=request.user)
            _track_job(request, job)
            messages.success(request, _('Migration of branch {branch} in progress').format(branch=branch))
            return redirect(branch.get_absolute_url())

        return render(
            request,
            self.template_name,
            {
                'branch': branch,
                'form': form,
                'action_permitted': action_permitted,
            },
        )


@register_model_view(Branch, 'recover')
class BranchRecoverView(generic.ObjectView):
    """
    Reset a branch which is stuck in a transitional status because the job responsible for it is no
    longer running (see issue #622).
    """

    queryset = Branch.objects.all()
    template_name = 'netbox_branching/branch_recover.html'

    def get_required_permission(self):
        return 'netbox_branching.change_branch'

    def _get_context(self, request, branch, form):
        job, is_stuck = branch.check_stuck()
        new_status = BranchStatusChoices.RECOVERY_STATUS.get(branch.status)
        return {
            'branch': branch,
            'form': form,
            'job': job,
            'is_stuck': is_stuck,
            'new_status': new_status,
            'new_status_display': dict(BranchStatusChoices).get(new_status, new_status),
            'recovery_description': BranchStatusChoices.RECOVERY_DESCRIPTIONS.get(branch.status),
        }

    def get(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        if branch.status not in BranchStatusChoices.TRANSITIONAL:
            messages.error(request, _('This branch is not in a transitional status.'))
            return redirect(branch.get_absolute_url())

        form = forms.RecoverBranchForm(branch)

        return render(request, self.template_name, self._get_context(request, branch, form))

    def post(self, request, **kwargs):
        branch = self.get_object(**kwargs)
        if branch.status not in BranchStatusChoices.TRANSITIONAL:
            messages.error(request, _('This branch is not in a transitional status.'))
            return redirect(branch.get_absolute_url())

        form = forms.RecoverBranchForm(branch, request.POST)
        if form.is_valid():
            # Determine this before recovering, since the reset overwrites the branch's status.
            retry = bool(branch.status in BranchStatusChoices.RECOVERY_RETRYABLE and form.cleaned_data.get('retry'))
            # The operator has explicitly confirmed that the operation is no longer running, so
            # recover the branch even if a job record still claims otherwise (the record may have
            # been purged, or its worker may have died in a way RQ cannot report).
            new_status = branch.force_recover(user=request.user, retry=retry)
            status_label = dict(BranchStatusChoices).get(new_status, new_status)
            if retry:
                message = _('Branch {branch} has been reset to {status} and the operation re-queued.')
            else:
                message = _('Branch {branch} has been reset to {status}.')
            messages.success(request, message.format(branch=branch, status=status_label))
            return redirect(branch.get_absolute_url())

        return render(request, self.template_name, self._get_context(request, branch, form))


class BranchBulkImportView(generic.BulkImportView):
    queryset = Branch.objects.all()
    model_form = forms.BranchImportForm


class BranchBulkEditView(generic.BulkEditView):
    queryset = Branch.objects.all()
    filterset = filtersets.BranchFilterSet
    table = tables.BranchTable
    form = forms.BranchBulkEditForm


class BranchBulkDeleteView(generic.BulkDeleteView):
    queryset = Branch.objects.all()
    filterset = filtersets.BranchFilterSet
    table = tables.BranchTable


class BranchBulkMigrateView(GetReturnURLMixin, BaseMultiObjectView):
    queryset = Branch.objects.all()
    table = tables.BranchTable
    template_name = 'netbox_branching/branch_bulk_migrate.html'

    def get_required_permission(self):
        return 'netbox_branching.migrate_branch'

    def get(self, request):
        return redirect(self.get_return_url(request))

    def _get_form(self, *args, **kwargs):
        # self.queryset is already restricted to the branches the user may migrate; binding it to the
        # form makes it reject any other PK rather than migrate it.
        form = forms.BulkMigrateBranchForm(*args, **kwargs)
        form.fields['pk'].queryset = self.queryset
        return form

    def post(self, request):
        if '_confirm' in request.POST:
            form = self._get_form(request.POST)
            if form.is_valid():
                branches = [
                    branch
                    for branch in form.cleaned_data['pk']
                    if branch.status == BranchStatusChoices.PENDING_MIGRATIONS and branch.can_migrate
                ]
                skipped = len(form.cleaned_data['pk']) - len(branches)
                count = len(branches)
                for branch in branches:
                    MigrateBranchJob.enqueue(instance=branch, user=request.user)
                if count:
                    messages.success(request, _('Queued migration jobs for {count} branch(es).').format(count=count))
                if skipped:
                    messages.warning(
                        request, _('Skipped {skipped} branch(es) that cannot be migrated.').format(skipped=skipped)
                    )
            return redirect(self.get_return_url(request))

        # Show confirmation page — validate PKs through the form, filter to branches that can actually be migrated
        form = self._get_form(request.POST)
        if not form.is_valid():
            return redirect(self.get_return_url(request))

        branches = [
            branch
            for branch in form.cleaned_data['pk']
            if branch.status == BranchStatusChoices.PENDING_MIGRATIONS and branch.can_migrate
        ]
        table = self.table(branches, orderable=False)

        if not table.rows:
            messages.warning(request, _('No branches with pending migrations were selected.'))
            return redirect(self.get_return_url(request))

        form = self._get_form(initial={'pk': [b.pk for b in branches]})

        return render(
            request,
            self.template_name,
            {
                'form': form,
                'table': table,
                'return_url': self.get_return_url(request),
            },
        )


#
# Change diffs
#


class ChangeDiffListView(generic.ObjectListView):
    queryset = ChangeDiff.objects.all()
    filterset = filtersets.ChangeDiffFilterSet
    filterset_form = forms.ChangeDiffFilterForm
    table = tables.ChangeDiffTable

    def get_queryset(self, request):
        # A change belongs to its branch, so hide those of branches the user may not view
        return super().get_queryset(request).filter(branch__in=get_branches_for_user(request.user))


@register_model_view(ChangeDiff)
class ChangeDiffView(generic.ObjectView):
    queryset = ChangeDiff.objects.all()
    actions = ()
    layout = layout.Layout(
        layout.Row(
            layout.Column(panels.ChangeDiffPanel()),
            layout.Column(panels.ChangeDiffConflictsPanel()),
        ),
        # Original vs. branch
        layout.Row(
            layout.Column(panels.ChangeDiffDataPanel('original', 'altered_in_modified', 'removed'), width=4),
            layout.Column(panels.ChangeDiffDataPanel('modified', 'altered_in_modified', 'added'), width=4),
            layout.Column(panels.ChangeDiffDifferencePanel('branch_diff_removed', 'branch_diff_added'), width=4),
        ),
        # Original vs. main (only when main has diverged)
        layout.Row(
            layout.Column(
                panels.ChangeDiffDataPanel('original', 'altered_in_current', 'removed', requires='main_diff_added'),
                width=4,
            ),
            layout.Column(
                panels.ChangeDiffDataPanel('current', 'altered_in_current', 'added', requires='main_diff_added'),
                width=4,
            ),
            layout.Column(
                panels.ChangeDiffDifferencePanel(
                    'main_diff_removed', 'main_diff_added', requires='main_diff_added', title=_('Difference (Main)')
                ),
                width=4,
            ),
        ),
        layout.Row(
            layout.Column(PluginContentPanel('left_page')),
            layout.Column(PluginContentPanel('right_page')),
        ),
        layout.Row(
            layout.Column(PluginContentPanel('full_width_page')),
        ),
        breadcrumbs=[Breadcrumb(label=str)],
    )

    def get_queryset(self, request):
        # A change belongs to its branch, so hide those of branches the user may not view
        return super().get_queryset(request).filter(branch__in=get_branches_for_user(request.user))

    def get_extra_context(self, request, instance):
        # Safely compute altered field sets only when the required data is present
        altered_in_modified = instance.altered_in_modified if instance.original and instance.modified else set()
        altered_in_current = instance.altered_in_current if instance.original and instance.current else set()
        # Compute branch diff (original → modified)
        if instance.original and instance.modified and altered_in_modified:
            branch_diff_removed = {k: instance.original[k] for k in altered_in_modified}
            branch_diff_added = {k: instance.modified[k] for k in altered_in_modified}
        else:
            branch_diff_removed = branch_diff_added = None

        # Compute main diff (original → current)
        if instance.original and instance.current and altered_in_current:
            main_diff_removed = {k: instance.original[k] for k in altered_in_current}
            main_diff_added = {k: instance.current[k] for k in altered_in_current}
        else:
            main_diff_removed = main_diff_added = None

        return {
            'altered_in_modified': altered_in_modified,
            'altered_in_current': altered_in_current,
            'branch_diff_removed': branch_diff_removed,
            'branch_diff_added': branch_diff_added,
            'main_diff_removed': main_diff_removed,
            'main_diff_added': main_diff_added,
        }
