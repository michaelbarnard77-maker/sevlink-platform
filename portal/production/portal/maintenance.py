"""Authenticated maintenance API. Never serialize a model's __dict__ or internal fields."""
import json
import hashlib
import uuid
import re
from functools import wraps

from django import forms
from django.conf import settings
from django.db import transaction, IntegrityError
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods
from django.contrib.auth.decorators import login_required

from .staff_access import can_schedule,can_pay
from .models import Audit, Membership, Property, MaintenanceRequest, MaintenanceStatusEvent

CATEGORIES = (
    'Plumbing', 'Electrical', 'Doors & locks', 'Painting', 'Tiling',
    'General maintenance', 'Roofing', 'Gutters & Downpipes', 'Damp & Waterproofing',
    'Ceilings & Drywall', 'Carpentry & Cupboards', 'Windows & Glass',
    'Gates & Garage Doors', 'Appliances', 'Air Conditioning & Ventilation',
    'Gardens & Outdoor Areas', 'Pest Control', 'Cleaning & Waste Removal',
    'Renovations & Refurbishments',
)
S = MaintenanceRequest.Status
TRANSITIONS = {
    S.AWAITING_REVIEW: (S.REVIEWED, S.CANCELLED),
    S.REVIEWED: (S.IN_PROGRESS, S.SCHEDULED, S.ON_SITE, S.CANCELLED),
    S.IN_PROGRESS: (S.SCHEDULED, S.ON_SITE, S.COMPLETED, S.CANCELLED),
    S.SCHEDULED: (S.ON_SITE,S.COMPLETED,S.CANCELLED),
    S.ON_SITE: (S.COMPLETED,S.CANCELLED),
    S.ATTENDED: (S.COMPLETED,S.CANCELLED),
    S.COMPLETED: (), S.CANCELLED: (), S.CLOSED: (),
}


def access(user):
    # Cross-agency access is explicit: ordinary is_staff users do not qualify.
    if user.is_active and user.is_superuser:
        return 'superadmin', None
    from .staff_access import can_schedule,can_pay
    if can_schedule(user) or can_pay(user): return 'operations',None
    membership = Membership.objects.filter(user=user).first()
    if user.is_active and membership and membership.role in (Membership.ADMIN, Membership.PM, Membership.TENANT, Membership.CLIENT):
        if membership.role==Membership.CLIENT and not hasattr(user,'private_client'):return None,None
        if membership.role==Membership.CLIENT and not user.private_client.portal_active:return None,None
        return membership.role, membership
    return None, None


def properties_for(user):
    role, membership = access(user)
    if role == 'superadmin':
        return Property.objects.all()
    if not membership:
        return Property.objects.none()
    qs = Property.objects.filter(agency=membership.agency)
    if role in (Membership.ADMIN, Membership.CLIENT):
        return qs
    if role == Membership.PM:
        return qs.filter(manager=user)
    return qs.filter(tenancy__user=user, tenancy__active=True).distinct()


def requests_for(user):
    role, _ = access(user)
    qs = MaintenanceRequest.objects.filter(property__in=properties_for(user))
    if role == Membership.CLIENT:
        qs=qs.filter(private_client__user=user,private_client__portal_active=True)
    if role == Membership.TENANT:
        qs = qs.filter(Q(reported_by=user)|Q(activities__recipient_notifications__user=user,activities__details__action='Please confirm attendance date')).distinct()
    return qs.select_related('property__agency', 'property__manager').prefetch_related('status_events', 'attachments', 'activities', 'comments', 'quotations')


def api_access(view):
    @wraps(view)
    @never_cache
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated or not request.user.is_active:
            return JsonResponse({'error': 'Authentication required.'}, status=401)
        if not access(request.user)[0]:
            return JsonResponse({'error': 'No maintenance workspace access.'}, status=403)
        return view(request, *args, **kwargs)
    return wrapped


def payload(request, allowed):
    if request.content_type != 'application/json':
        raise ValueError('Send application/json.')
    if len(request.body) > 16384:
        raise ValueError('Request is too large.')
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise ValueError('Invalid JSON.')
    if not isinstance(data, dict) or set(data) - set(allowed):
        raise ValueError('Unexpected request fields.')
    return data


def property_data(prop):
    return {'id': str(prop.pk), 'name': prop.name, 'address': prop.address,
            'agency': prop.agency.name,
            'manager': (prop.manager.get_full_name() or 'Property manager') if prop.manager else 'Unassigned'}


def register_row(job, role):
    """Lists load a small row; opening a job loads its full authorised detail."""
    from .workflow import stage
    return dict(id=str(job.pk),reference=job.reference,legacy_reference='SV-'+str(job.pk).upper(),
        client_type='private' if job.private_client_id else 'agency',property=property_data(job.property),
        title=job.title,category=job.category,status=job.status,status_label=job.get_status_display(),
        urgency=job.urgency,created_at=job.created_at.isoformat(),
        workflow={'stage':stage(job)} if role in ('superadmin','operations') else {})


def serialize(job, user):
    from .attachments import attachment_data
    from .events import activity_data
    from .collaboration import comment_data
    from .quotations import quote_data
    from .invoices import invoice_data
    from .attachments import visible_attachments
    role, _ = access(user)
    can_update = role in ('superadmin', Membership.ADMIN, Membership.PM)
    from .workflow import data as workflow_data, tab_attention
    result = {
        'workflow': workflow_data(job,user),
        'id': str(job.pk), 'reference': job.reference, 'legacy_reference': 'SV-' + str(job.pk).upper(), 'request_reference': job.request_reference, 'official_job_reference': job.reference if job.job_number else None, 'historical_reference': job.legacy_job_reference, 'urgency': job.urgency,
        'client_type':'private' if job.private_client_id else 'agency',
        'property': property_data(job.property), 'title': job.title,
        'description': job.description, 'category': job.category,
        'status': job.status, 'status_label': job.get_status_display(),
        'attachments': [attachment_data(a) for a in visible_attachments(job, user)],
        'tenant_comments_allowed': job.tenant_comments_allowed,
        'comments': [comment_data(c, user) for c in job.comments.all() if (user.is_superuser or c.visibility in (('shared',) if role==Membership.TENANT else ('shared','agency'))) and (role != Membership.TENANT or job.tenant_comments_allowed)],
        'quotations': [quote_data(q, user) for q in job.quotations.all() if user.is_superuser or q.status != 'draft'] if role != Membership.TENANT else [],
        'invoices': [invoice_data(i, user) for i in job.invoices.select_related('document').prefetch_related('payments__actor') if user.is_superuser or (i.visibility == 'shared' and i.subcontractor_id is None)] if role != Membership.TENANT else [],
        'activity': [activity_data(e, user) for e in job.activities.all()
                     if (user.is_superuser or e.visibility == 'shared') and (role != Membership.TENANT or (not e.kind.startswith(('quote_', 'invoice_')) and (job.tenant_comments_allowed or e.kind != 'comment_added')))],
        'version': job.version, 'created_at': job.created_at.isoformat(),
        'updated_at': job.updated_at.isoformat(),
        'allowed_statuses': [{'value': s, 'label': S(s).label} for s in TRANSITIONS[job.status] if user.is_superuser or s not in ('scheduled','on_site','attended')] if can_update else [],
        'history': [{'status': event.status, 'label': S(event.status).label, 'at': event.at.isoformat()}
                    for event in job.status_events.all()],
    }
    if role==Membership.CLIENT:
        from .models import PrivateClientLink
        latest=PrivateClientLink.objects.filter(request=job,purpose='quote').order_by('-created_at','-pk').first()
        for quote in result['quotations']:
            quote['can_decide']=bool(latest and not latest.revoked_at and str(latest.quotation_id)==quote['id'] and latest.quote_version==quote['version'] and quote['status']=='sent')
    if can_schedule(user):result['can_edit_internal_notes']=True
    result['tab_attention']=tab_attention(job,user,result)
    return result


class ReportForm(forms.Form):
    property = forms.ModelChoiceField(queryset=Property.objects.none())
    title = forms.CharField(max_length=180)
    description = forms.CharField(max_length=2500)
    category = forms.ChoiceField(choices=[(c, c) for c in CATEGORIES])
    access_information = forms.CharField(max_length=2500,required=False)
    urgency = forms.ChoiceField(choices=[('normal','Normal'),('urgent','Urgent'),('safety','Safety concern')],required=False)

    def clean_urgency(self):
        return self.cleaned_data.get('urgency') or 'normal'

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['property'].queryset = properties_for(user)


@api_access
@require_GET
@ensure_csrf_cookie
def context(request):
    role, _ = access(request.user)
    return JsonResponse({
        'user': {'name': request.user.get_full_name() or request.user.username, 'role': role},
        'can_report': role in (Membership.TENANT,Membership.PM,Membership.ADMIN),
        'can_schedule': can_schedule(request.user),
        'can_supplier_payments': can_pay(request.user),
        'properties': [property_data(p) for p in properties_for(request.user).select_related('agency', 'manager')],
        'categories': [c for c in CATEGORIES if c != 'Renovations & Refurbishments'],
    })


def register_projection(user, params):
    """Adapt the demo register filters to the existing authorised queryset."""
    scoped=requests_for(user)
    qs=scoped
    search=params.get('search','').strip()
    if len(search)>180:raise ValueError('Search is too long.')
    if search:
        match=Q(title__icontains=search)|Q(description__icontains=search)|Q(category__icontains=search)|Q(property__address__icontains=search)|Q(property__name__icontains=search)|Q(property__agency__name__icontains=search)|Q(property__manager__first_name__icontains=search)|Q(property__manager__last_name__icontains=search)
        number=re.fullmatch(r'(REQ|SV)-(\d+)',search,re.I)
        if number and len(number[2])<=10:match|=Q(**{('request_number' if number[1].upper()=='REQ' else 'job_number'):int(number[2])})
        try:match|=Q(pk=uuid.UUID(re.sub(r'^SV-','',search,flags=re.I)))
        except ValueError:pass
        qs=qs.filter(match)
    bucket=params.get('bucket','all')
    if bucket not in ('all','open','closed','cancelled'):raise ValueError('Invalid job category.')
    if bucket=='open':qs=qs.exclude(status__in=['closed','cancelled'])
    elif bucket!='all':qs=qs.filter(status=bucket)
    for field,lookup in [('property','property_id'),('agency','property__agency_id')]:
        if params.get(field):
            try:value=uuid.UUID(params[field])
            except (ValueError,TypeError):raise ValueError('Invalid location or agency filter.')
            qs=qs.filter(**{lookup:value})
    for field,choices in [('status',S.values),('urgency',['normal','high','urgent','safety']),('category',CATEGORIES)]:
        if params.get(field):
            if params[field] not in choices:raise ValueError('Invalid '+field+' filter.')
            qs=qs.filter(**{field:params[field]})
    if params.get('stage'):
        from .workflow import stage,STAGES
        if not user.is_superuser or params['stage'] not in dict(STAGES):raise ValueError('Invalid Operations pipeline stage.')
        qs=qs.filter(pk__in=[j.pk for j in qs if stage(j)==params['stage']])
    ordering={'newest':('-created_at','pk'),'oldest':('created_at','pk'),'property':('property__address','pk')}
    sort=params.get('sort','newest')
    if sort not in ordering:raise ValueError('Invalid register sort order.')
    # Facets and bucket counts derive only from the same authorised portfolio.
    props=list(scoped.order_by('property__address').values('property_id','property__address').distinct())
    agencies=list(scoped.order_by('property__agency__name').values('property__agency_id','property__agency__name').distinct()) if user.is_superuser else []
    metadata=dict(total_count=scoped.count(),buckets=dict(all=scoped.count(),open=scoped.exclude(status__in=['closed','cancelled']).count(),closed=scoped.filter(status='closed').count(),cancelled=scoped.filter(status='cancelled').count()),
        properties=[dict(id=str(p['property_id']),label=p['property__address']) for p in props],agencies=[dict(id=str(a['property__agency_id']),label=a['property__agency__name']) for a in agencies],categories=sorted(set(scoped.values_list('category',flat=True))),statuses=[dict(value=v,label=S(v).label) for v in sorted(set(scoped.values_list('status',flat=True)))])
    if user.is_superuser:
        from .workflow import STAGES
        metadata['stages']=[dict(id=k,label=label) for k,label in STAGES]
    return qs.order_by(*ordering[sort]),metadata


@api_access
@require_http_methods(['GET', 'POST'])
def collection(request):
    if request.method == 'GET':
        try:
            page = int(request.GET.get('page', '1'))
            if page < 1 or page > 1000000:
                raise ValueError
        except ValueError:
            return JsonResponse({'error': 'Invalid page.'}, status=400)
        metadata={}
        try:qs,metadata=register_projection(request.user,request.GET) if request.GET.get('register')=='1' else (requests_for(request.user),{})
        except ValueError as error:return JsonResponse({'error':str(error)},status=400)
        count = qs.count()
        summary=request.GET.get('summary')=='1'
        if summary:qs=qs.prefetch_related(None)
        jobs = qs[(page - 1) * 50:page * 50]
        role,_=access(request.user)
        return JsonResponse({'register':metadata,'results': [register_row(j,role) if summary else serialize(j, request.user) for j in jobs], 'count': count,
                             'next': page + 1 if page * 50 < count else None})
    if access(request.user)[0] not in (Membership.TENANT,Membership.PM,Membership.ADMIN):
        return JsonResponse({'error': 'Only authorised tenants and agency users can submit reports.'}, status=403)
    from . import attachments
    keys = []
    submission_key = None
    fingerprint = ''
    try:
        if request.headers.get('Idempotency-Key'):
            try:
                submission_key = uuid.UUID(request.headers['Idempotency-Key'])
            except ValueError:
                raise ValueError('Idempotency-Key must be a UUID.')
        if request.content_type == 'multipart/form-data':
            data, uploads = attachments.multipart(request, ('property', 'title', 'description', 'category', 'urgency', 'access_information', 'job_type', 'access_responsibility', 'limit', 'request_call', 'contact_name', 'contact_phone'))
        else:
            data = payload(request, ('property', 'title', 'description', 'category', 'urgency', 'access_information', 'job_type', 'access_responsibility', 'limit', 'request_call', 'contact_name', 'contact_phone'))
            uploads = []
        if any(not isinstance(value, str) for value in data.values()):
            raise ValueError('Report fields must be text.')
        direct = access(request.user)[0] in (Membership.PM,Membership.ADMIN)
        renovation = data.get('category') == 'Renovations & Refurbishments'
        callback = {key: data.pop(key) for key in ('request_call', 'contact_name', 'contact_phone') if key in data}
        if renovation and not direct:
            return JsonResponse({'error': 'Only property managers and agency administrators can request renovations or refurbishments.'}, status=403)
        if callback and not renovation:
            raise ValueError('Callback details are only available for refurbishment and renovation requests.')
        if renovation:
            if callback.get('request_call', '0') not in ('0', '1'):
                raise ValueError('Choose whether you would like a call.')
            if callback.get('request_call') == '1':
                name = callback.get('contact_name', '').strip()
                phone = callback.get('contact_phone', '').strip()
                if not name or len(name) > 120 or not re.fullmatch(r'[+()0-9 .-]{7,40}', phone):
                    raise ValueError('Please enter the contact name and a valid callback phone number.')
                data['description'] = 'CALL REQUESTED\nContact: ' + name + '\nPhone: ' + phone + '\n\n' + (data.get('description', '').strip() or 'Please call to discuss the proposed refurbishment or renovation.')
            elif not data.get('description', '').strip():
                raise ValueError('Describe the refurbishment or renovation you would like.')
        routing = {key:data.pop(key) for key in ('job_type','access_responsibility','limit') if key in data}
        if routing and not direct:
            raise ValueError('Only the property manager can authorise and route a repair.')
        form = ReportForm(data, user=request.user)
        if not form.is_valid():
            return JsonResponse({'error': 'Please check the report fields.', 'fields': form.errors.get_json_data()}, status=400)
        prepared = attachments.prepare(uploads)
        if renovation and any(not item['content_type'].startswith('image/') for item in prepared):
            raise ValueError('Please attach photos only to refurbishment and renovation requests.')
        if access(request.user)[0]=='tenant' and data.get('urgency') not in (None,'','normal','safety'):
            raise ValueError('Tenants may flag a safety concern; only the property manager selects official urgency.')
        fingerprint = hashlib.sha256(json.dumps({
            'fields': {key: str(value.pk) if key == 'property' else value for key, value in form.cleaned_data.items() if not ((key=='urgency' and value=='normal') or (key=='access_information' and not value))},
            **({'routing':routing} if routing else {}),
            'attachments': [(item['filename'], hashlib.sha256(item['data']).hexdigest()) for item in prepared],
        }, sort_keys=True).encode()).hexdigest()
        with transaction.atomic():
            if submission_key:
                existing = MaintenanceRequest.objects.filter(submission_key=submission_key).first()
                if existing:
                    if existing.reported_by_id != request.user.pk or existing.submission_fingerprint != fingerprint:
                        return JsonResponse({'error': 'Idempotency key conflicts with an earlier report.'}, status=409)
                    return JsonResponse(serialize(get_object_or_404(requests_for(request.user), pk=existing.pk), request.user))
            job = MaintenanceRequest.objects.create(reported_by=request.user,workflow_version=1,jobs_payment_route='pending',safety_concern=form.cleaned_data.get('urgency')=='safety', submission_key=submission_key,
                                                     submission_fingerprint=fingerprint, **{**form.cleaned_data,'urgency':'normal'})
            if direct:
                from .workflow import review_request
                review_request(job,request.user,dict(job_type=routing.get('job_type','quoted'),
                    urgency='urgent' if form.cleaned_data.get('urgency')=='safety' else form.cleaned_data.get('urgency','normal'),
                    access_responsibility=routing.get('access_responsibility',job.property.access_responsibility or 'pm'),
                    access_information=form.cleaned_data.get('access_information',''),limit=routing.get('limit')))
                job.save()
            if not direct:
                MaintenanceStatusEvent.objects.create(request=job, actor=request.user, status=job.status)
            Audit.objects.create(agency=job.property.agency, actor=request.user,
                                 action='Maintenance request submitted', object_id=str(job.pk))
            attachments.save_files(job, request.user, prepared, keys)
            from .events import record
            record(job, request.user, 'job_submitted', 'submitted:' + str(job.pk), {'status': job.status})
    except IntegrityError:
        attachments.cleanup(keys)
        existing = MaintenanceRequest.objects.filter(submission_key=submission_key).first() if submission_key else None
        if existing and existing.reported_by_id == request.user.pk and existing.submission_fingerprint == fingerprint:
            return JsonResponse(serialize(get_object_or_404(requests_for(request.user), pk=existing.pk), request.user))
        raise
    except ValueError as error:
        attachments.cleanup(keys)
        return JsonResponse({'error': str(error)}, status=400)
    except attachments.UploadStorageError:
        attachments.cleanup(keys)
        return JsonResponse({'error': 'Attachment storage is unavailable. Report was not saved.'}, status=503)
    except Exception:
        attachments.cleanup(keys)
        raise
    return JsonResponse(serialize(requests_for(request.user).get(pk=job.pk), request.user), status=201)


@api_access
@require_http_methods(['GET', 'PATCH'])
def detail(request, job_id):
    job = get_object_or_404(requests_for(request.user), pk=job_id)
    if request.method == 'GET':
        return JsonResponse(serialize(job, request.user))
    if access(request.user)[0] not in ('superadmin', Membership.ADMIN, Membership.PM):
        return JsonResponse({'error': 'Only an authorized manager can update status.'}, status=403)
    try:
        data = payload(request, ('status', 'version'))
        if set(data) != {'status', 'version'} or type(data['version']) is not int or not isinstance(data['status'], str):
            raise ValueError('Status and integer version are required.')
    except ValueError as error:
        return JsonResponse({'error': str(error)}, status=400)
    return update_status(request.user,job,data)


def update_status(user,job,data,operations=False):
    from .staff_access import can_schedule
    if operations and not can_schedule(user): return JsonResponse({'error':'Scheduling access required.'},status=403)
    if data.get('status') in ('scheduled','on_site','attended') and not can_schedule(user):
        return JsonResponse({'error':'Operations progress updates only.'},status=403)
    if data['version'] != job.version:
        return JsonResponse({'error': 'This request changed. Refresh before updating.'}, status=409)
    if data['status'] not in TRANSITIONS[job.status]:
        return JsonResponse({'error': 'Invalid status transition.'}, status=400)
    with transaction.atomic():
        if job.workflow_version:
            if job.closed_at:return JsonResponse({'error':'Closed jobs retain their history.'},status=409)
            if data['status'] in ('completed','in_progress','on_site','attended') and not user.is_superuser:return JsonResponse({'error':'Operations controls job progress.'},status=403)
            if data['status']=='completed':
                from .workflow import completion_valid
                if not completion_valid(job):return JsonResponse({'error':'Completion report and required photographs must be accepted first.'},status=409)
        if data['status'] == 'scheduled' or (job.workflow_version and data['status'] in ('in_progress','on_site','attended')):
            locked = MaintenanceRequest.objects.select_for_update().get(pk=job.pk)
            from .customer_portal import deposit_state
            if not deposit_state(locked)['ready']:
                return JsonResponse({'error':'Confirm the 50% customer deposit or an authorised scheduling arrangement before marking work scheduled.'},status=409)
        updated = MaintenanceRequest.objects.filter(
            pk=job.pk, version=data['version'], property__in=Property.objects.all() if operations else properties_for(user)
        ).update(
            status=data['status'], version=F('version') + 1, updated_at=timezone.now())
        if not updated:
            return JsonResponse({'error': 'This request changed. Refresh before updating.'}, status=409)
        MaintenanceStatusEvent.objects.create(request=job, actor=user, status=data['status'])
        from .events import record
        kind = {'cancelled': 'job_cancelled', 'completed': 'job_completed'}.get(data['status'], 'status_changed')
        record(job, user, kind, f'status:{job.pk}:{job.version + 1}', {'status': data['status']})
        Audit.objects.create(agency=job.property.agency, actor=user,
                             action='Maintenance status: ' + data['status'], object_id=str(job.pk))
        if data['status']=='completed':
            job.refresh_from_db()
            from .completion_delivery import maybe_queue
            maybe_queue(job,user)
    return JsonResponse({'status':data['status'],'version':data['version']+1}) if operations else JsonResponse(serialize(requests_for(user).get(pk=job.pk),user))


@login_required
@never_cache
@ensure_csrf_cookie
@require_GET
def workspace(request):
    if not access(request.user)[0]:
        return HttpResponse('No maintenance workspace access.', status=403)
    if access(request.user)[0]==Membership.CLIENT:
        from django.shortcuts import redirect
        return redirect('private_client_portal')
    # Reuse the existing portal shell and all its CSS, without running demo scripts
    # or embedding demo identities/private browser data in the authenticated UI.
    html = (settings.PORTAL_UI_DIR / 'index.html').read_text(encoding='utf-8')
    from django.templatetags.static import static
    html = html.replace('<head>', '<head><base href="' + static('maintenance-ui/') + '">', 1)
    html = re.sub(r'<script\b[^>]*>.*?</script>', '', html, flags=re.DOTALL)
    html = html.replace('</head>', '<link rel="stylesheet" href="'+static('calendar.css')+'"><link rel="stylesheet" href="'+(static('workflow.css')+'?v=professional-controls-20261201')+'"><link rel="stylesheet" href="'+(static('premium-portal.css')+'?v=weekday-attendance-20261106-9')+'"></head>')
    html = html.replace('src="sevlink-logo.png"', 'src="'+static('landing/assets/sevlink-logo.png')+'"')
    html = html.replace('<body>', '<body class="sevlink-workspace">', 1)
    html = html.replace('content="#101c31"', 'content="#102e46"')
    html = html.replace('</head>', '<link rel="stylesheet" href="'+static('corporate.css')+'?v=professional-controls-20261201"><script src="'+static('corporate-ui.js')+'?v=professional-controls-20261201"></script><script src="'+static('repair-wizard.js')+'?v=professional-controls-20261201"></script></head>')
    html = html.replace('</head>', '<link rel="stylesheet" href="'+static('professional-controls.css')+'?v=20261201"></head>')
    html = html.replace('</head>', '<link rel="stylesheet" href="'+static('back-buttons.css')+'?v=20261201"></head>')
    html = html.replace('</head>', '<script src="'+static('live-sync.js')+'?v=live-pots-20261109"></script></head>')
    html = html.replace('</body>', '<script src="'+static('internal-job-notes.js')+'?v=20261113"></script><script src="'+(static('workflow-ui.js')+'?v=professional-controls-20261201')+'"></script><script src="' + (static('maintenance.js')+'?v=professional-controls-20261201') + '"></script></body>')
    # Avoid exposing the sample identity/demo labels in the first server response.
    html = re.sub(r'<div class="profile">.*?</header>', '<div class="profile"></div></header>', html, flags=re.DOTALL)
    html = re.sub(r'<nav id="nav">.*?</nav>', '<nav id="nav"></nav>', html, flags=re.DOTALL)
    html = re.sub(r'<footer>.*?</footer>', '<footer>Sevlink · Property maintenance · Private workspace</footer>', html, flags=re.DOTALL)
    return HttpResponse(html)
