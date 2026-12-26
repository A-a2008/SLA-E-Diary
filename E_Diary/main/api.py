import os
import re
import json
import datetime
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET

from .models import (
    OutgoingMessage, Case, DiaryEntry, UserProfile,
    TelegramUpdate, Reminder, ReminderFrequency, MediationStatus,
)
from .constants import COURT_LABELS, CONSUMER_COURTS

logger = logging.getLogger(__name__)

API_TOKEN = os.getenv('API_TOKEN')


def _check_token(request):
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        auth = auth[7:]
    if not auth.strip():
        auth = request.GET.get('token', '')
    if not API_TOKEN or auth != API_TOKEN:
        return JsonResponse({'error': 'Unauthorized'}, status=401)


@csrf_exempt
@require_GET
def pending_messages(request):
    resp = _check_token(request)
    if resp:
        return resp

    try:
        limit = int(request.GET.get('limit', '50'))
    except (ValueError, TypeError):
        limit = 50
    limit = max(1, min(limit, 200))

    msgs = OutgoingMessage.objects.filter(sent=False).order_by('created_at')[:limit]
    data = [{'id': m.id, 'chat_id': m.chat_id, 'text': m.text} for m in msgs]
    return JsonResponse({'messages': data})


@csrf_exempt
@require_POST
def mark_sent(request, msg_id):
    resp = _check_token(request)
    if resp:
        return resp
    try:
        msg = OutgoingMessage.objects.get(id=msg_id, sent=False)
        msg.sent = True
        msg.sent_at = timezone.now()
        msg.save(update_fields=['sent', 'sent_at'])
        return JsonResponse({'ok': True})
    except OutgoingMessage.DoesNotExist:
        return JsonResponse({'error': 'Not found or already sent'}, status=404)


@csrf_exempt
@require_POST
def mark_sent_batch(request):
    resp = _check_token(request)
    if resp:
        return resp
    try:
        body = json.loads(request.body)
        ids = body.get('ids', [])
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    if not ids:
        return JsonResponse({'error': 'ids required'}, status=400)

    now = timezone.now()
    updated = OutgoingMessage.objects.filter(
        id__in=ids, sent=False
    ).update(sent=True, sent_at=now)
    return JsonResponse({'ok': True, 'sent': list(ids[:updated]), 'count': updated})


@csrf_exempt
@require_GET
def ecourts_pending(request):
    """Return cases that need eCourts fetching.

    Two groups:
      - pending:  ecourts_status='pending' (queued by user)
      - refresh:  any case with CNR having DiaryEntries missing ecourts_business
                  (even if advocate entry exists with a next date).
                  Uses Asia/Kolkata date.
    """
    resp = _check_token(request)
    if resp:
        return resp

    today = timezone.localtime(timezone.now()).date()
    force = request.GET.get('force') == 'true'
    update_only = request.GET.get('update') == 'true'

    from django.db.models import OuterRef, Subquery, Exists, Q

    pending = Case.objects.filter(
        ecourts_status='pending', cnr__isnull=False, disposed=False
    ).exclude(cnr='').exclude(court__in=CONSUMER_COURTS)

    cutoff = timezone.now() - datetime.timedelta(hours=6)

    latest_next_date = DiaryEntry.objects.filter(
        case=OuterRef('pk'), entry_type='business',
    ).order_by('-previous_date').values('next_date')[:1]

    has_no_entries = ~Exists(
        DiaryEntry.objects.filter(case=OuterRef('pk'), entry_type='business')
    )

    refresh_limit = 50 if force or update_only else 15

    refresh = Case.objects.exclude(
        ecourts_status='pending'
    ).filter(
        cnr__isnull=False, disposed=False,
    ).exclude(cnr='').exclude(court__in=CONSUMER_COURTS).annotate(
        last_next_date=Subquery(latest_next_date),
    ).filter(
        Q(ecourts_last_checked__isnull=True) | Q(ecourts_last_checked__lt=cutoff)
    ).filter(
        Q(last_next_date__lte=today) | Q(has_no_entries)
    ).distinct()[:refresh_limit]

    if force:
        refresh = Case.objects.filter(cnr__isnull=False, disposed=False).exclude(cnr='').exclude(court__in=CONSUMER_COURTS)

    def _serialize(case_qs):
        items = []
        for c in case_qs:
            already_fetched = list(
                DiaryEntry.objects.filter(
                    case=c, entry_type='business'
                ).exclude(ecourts_business='').exclude(ecourts_business__isnull=True)
                .values_list('previous_date', flat=True)
            )
            items.append({
                'id': c.id,
                'cnr': c.cnr,
                'case_type': c.case_type,
                'case_number': c.case_number,
                'case_year': c.case_year,
                'court': c.court,
                'court_hall': c.court_hall,
                'floor': c.floor,
                'representing': c.representing,
                'representing_parties': c.representing_parties,
                'party_1_total': c.party_1_total,
                'party_2_total': c.party_2_total,
                'already_fetched_dates': [d.strftime('%d-%m-%Y') for d in already_fetched if d],
            })
        return items

    return JsonResponse({
        'pending': _serialize(pending),
        'pending_total': pending.count(),
        'refresh': _serialize(refresh),
        'refresh_total': refresh.count(),
    })


@csrf_exempt
@require_POST
def ecourts_upsert(request):
    """Accept scraped eCourts data from the laptop and upsert DiaryEntry records."""
    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    case_id = body.get('case_id')
    status = body.get('status', '')
    entries = body.get('entries', [])
    ecourts_available = body.get('ecourts_available', True)

    if not case_id:
        return JsonResponse({'error': 'case_id required'}, status=400)

    try:
        case = Case.objects.get(id=case_id)
    except Case.DoesNotExist:
        return JsonResponse({'error': 'Case not found'}, status=404)

    def _parse_d(v):
        if not v:
            return None
        for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y'):
            try:
                return datetime.datetime.strptime(str(v), fmt).date()
            except ValueError:
                continue
        return None

    created = 0
    updated = 0

    for item in entries:
        biz_date = _parse_d(item.get('previous_date'))
        if not biz_date:
            continue
        biz_text = (item.get('business') or '').strip()
        if not biz_text:
            continue
        next_hearing = _parse_d(item.get('next_hearing'))
        stage = (item.get('stage') or '').strip()

        existing = DiaryEntry.objects.filter(
            case=case, previous_date=biz_date, entry_type='business'
        ).first()

        if existing:
            existing.ecourts_business = biz_text
            if next_hearing:
                existing.next_date = next_hearing
            if stage:
                existing.stage = stage
            existing._skip_summary_update = True
            existing.save()
            updated += 1
        else:
            court_label = COURT_LABELS.get(case.court, case.court)
            DiaryEntry.objects.create(
                case=case,
                entry_type='business',
                previous_date=biz_date,
                court=court_label,
                court_hall=case.court_hall,
                floor=case.floor,
                case_number_display=f"{case.case_type}/{case.case_number}/{case.case_year}",
                representing=case.representing,
                representing_parties=case.representing_parties,
                party_1_total=case.party_1_total,
                party_2_total=case.party_2_total,
                stage=stage,
                business='',
                ecourts_business=biz_text,
                business_summary=biz_text,
                next_date=next_hearing or biz_date,
            )
            created += 1

    # Update case status
    if not ecourts_available and not created and not updated:
        case.ecourts_status = 'unsupported'
    elif not entries and status != 'done':
        case.ecourts_status = 'no_data'
    else:
        case.ecourts_status = status or 'done'
    case.ecourts_last_checked = timezone.now()
    case.save()

    return JsonResponse({
        'ok': True,
        'case_id': case_id,
        'created': created,
        'updated': updated,
        'status': case.ecourts_status,
    })


@csrf_exempt
@require_POST
def queue_by_cnr(request):
    """Queue a case for eCourts sync by CNR and/or case_id.

    POST JSON: {"case_id": 123, "cnr": "KABC..."}
    - case_id required
    - cnr optional (updates the case's CNR if provided)
    """
    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    case_id = body.get('case_id')
    cnr = body.get('cnr', '').strip()

    if not case_id:
        return JsonResponse({'error': 'case_id required'}, status=400)

    try:
        case = Case.objects.get(id=case_id)
    except Case.DoesNotExist:
        return JsonResponse({'error': 'Case not found'}, status=404)

    if cnr:
        case.cnr = cnr

    from .constants import CONSUMER_COURTS
    if case.court in CONSUMER_COURTS:
        case.ecourts_status = 'unsupported'
        case.save()
        return JsonResponse({
            'ok': False,
            'error': 'Consumer court cases are not on eCourts — not queued.',
            'case_id': case_id,
            'cnr': case.cnr,
            'ecourts_status': case.ecourts_status,
        }, status=400)

    case.ecourts_status = 'pending'
    case.save()

    logger.info(f"Queued case {case_id} ({case.cnr}) for eCourts sync")
    return JsonResponse({
        'ok': True,
        'case_id': case_id,
        'cnr': case.cnr,
        'ecourts_status': 'pending',
    })


# ── TELEGRAM WORKER API (Option A: laptop owns Telegram + LLM) ──

def _clean_case_number(raw):
    raw = (raw or '').strip()
    parts = raw.replace(',', '/').replace(' ', '/').split('/')
    for p in parts:
        p = p.strip()
        if p.isdigit() and len(p) <= 6:
            return p
    return re.sub(r'[^0-9]', '', raw)


def _serialize_case(case):
    last_entry = case.diary_entries.order_by('-next_date').first()
    return {
        'id': case.id,
        'case_type': case.case_type,
        'case_number': case.case_number,
        'case_year': case.case_year,
        'case_display': f"{case.case_type}/{case.case_number}/{case.case_year}",
        'party_1': case.party_1,
        'party_2': case.party_2,
        'representing': case.representing,
        'represents_party_1': case.represents_party_1,
        'court_label': COURT_LABELS.get(case.court, case.court),
        'court_hall': case.court_hall,
        'mediation_status': case.mediation_status,
        'last_next_date': last_entry.next_date.isoformat() if last_entry and last_entry.next_date else None,
    }


def _upsert_entry_no_llm(case, entry_type, previous_date, advocate, business_text, stage, next_date, **extra):
    existing = DiaryEntry.objects.filter(
        case=case, previous_date=previous_date, entry_type=entry_type
    ).first()
    if existing:
        existing.business = business_text
        existing.stage = stage
        existing.next_date = next_date
        existing.advocate = advocate
        for k, v in extra.items():
            setattr(existing, k, v)
        existing._skip_summary_update = True
        existing.save()
        return existing

    entry = DiaryEntry(
        case=case,
        entry_type=entry_type,
        previous_date=previous_date,
        stage=stage,
        business=business_text,
        next_date=next_date,
        advocate=advocate,
        **extra,
    )
    entry._skip_summary_update = True
    entry.save()
    return entry


@csrf_exempt
@require_GET
def telegram_get_user(request):
    resp = _check_token(request)
    if resp:
        return resp

    chat_id = (request.GET.get('chat_id') or '').strip()
    if not chat_id:
        return JsonResponse({'error': 'chat_id required'}, status=400)

    profile = UserProfile.objects.select_related('user').filter(telegram_chat_id=chat_id).first()
    if not profile:
        return JsonResponse({'linked': False})

    user = profile.user
    return JsonResponse({
        'linked': True,
        'user_id': user.id,
        'username': user.username,
        'full_name': user.get_full_name() or user.username,
        'role': profile.role,
    })


@csrf_exempt
@require_POST
def telegram_link_user(request):
    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    chat_id = str(body.get('chat_id') or '').strip()
    code = str(body.get('code') or '').strip()
    if not chat_id or not code:
        return JsonResponse({'ok': False, 'error': 'chat_id and code required'}, status=400)
    if not (len(code) == 6 and code.isdigit()):
        return JsonResponse({'ok': False, 'error': 'Invalid code format.'}, status=400)

    profile = UserProfile.objects.select_related('user').filter(telegram_code=code).first()
    if not profile:
        return JsonResponse({'ok': False, 'error': 'Invalid code.'}, status=404)

    profile.telegram_chat_id = chat_id
    profile.telegram_code = None
    profile.save(update_fields=['telegram_chat_id', 'telegram_code'])

    user = profile.user
    return JsonResponse({
        'ok': True,
        'user_id': user.id,
        'username': user.username,
        'full_name': user.get_full_name() or user.username,
        'role': profile.role,
    })


@csrf_exempt
@require_POST
def telegram_match_case(request):
    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    case_type = (body.get('case_type') or '').strip()
    clean_cn = _clean_case_number(body.get('case_number') or '')
    case_year = body.get('case_year')
    try:
        case_year = int(case_year) if case_year else None
    except (ValueError, TypeError):
        case_year = None
    party_1 = (body.get('party_1') or '').strip()
    party_2 = (body.get('party_2') or '').strip()

    candidates = Case.objects.all()
    matches = []

    # Strategy 1: exact match on all provided non-empty fields
    exact = Q()
    has_any = False
    if case_type:
        exact &= Q(case_type__iexact=case_type)
        has_any = True
    if clean_cn:
        exact &= Q(case_number=clean_cn)
        has_any = True
    if case_year:
        exact &= Q(case_year=case_year)
        has_any = True
    if party_1:
        exact &= Q(party_1__icontains=party_1)
        has_any = True
    if party_2:
        exact &= Q(party_2__icontains=party_2)
        has_any = True
    if has_any:
        matches = list(candidates.filter(exact)[:5])

    # Strategy 2: case_type + case_number + case_year
    if not matches and case_type and clean_cn and case_year:
        matches = list(candidates.filter(
            case_type__iexact=case_type,
            case_number=clean_cn,
            case_year=case_year,
        )[:5])

    # Strategy 3: case_number + case_year (+ parties if provided)
    if not matches and clean_cn and case_year:
        f = Q(case_number=clean_cn, case_year=case_year)
        if party_1:
            f &= Q(party_1__icontains=party_1)
        if party_2:
            f &= Q(party_2__icontains=party_2)
        matches = list(candidates.filter(f)[:5])

    # Strategy 4: case_number + party_1 (+ party_2 if provided)
    if not matches and clean_cn and party_1:
        f = Q(case_number=clean_cn, party_1__icontains=party_1)
        if party_2:
            f &= Q(party_2__icontains=party_2)
        matches = list(candidates.filter(f)[:5])

    # Strategy 5: partial case_number + party_1 (+ party_2 if provided)
    if not matches and clean_cn and party_1:
        f = Q(case_number__icontains=clean_cn, party_1__icontains=party_1)
        if party_2:
            f &= Q(party_2__icontains=party_2)
        matches = list(candidates.filter(f)[:5])

    if not matches:
        return JsonResponse({'status': 'none', 'cases': []})

    status = 'exact' if len(matches) == 1 else 'ambiguous'
    return JsonResponse({
        'status': status,
        'cases': [_serialize_case(c) for c in matches],
    })


@csrf_exempt
@require_POST
def telegram_commit(request):
    from .telegram_bot_ai import parse_date

    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    chat_id = str(body.get('chat_id') or '').strip()
    update_id = body.get('update_id')
    action = (body.get('action') or '').strip()
    case_id = body.get('case_id')
    payload = body.get('payload') or {}

    if not chat_id:
        return JsonResponse({'ok': False, 'error': 'chat_id required'}, status=400)

    profile = UserProfile.objects.select_related('user').filter(telegram_chat_id=chat_id).first()
    if not profile:
        return JsonResponse({'ok': False, 'error': 'Telegram user not linked'}, status=403)

    if action not in ('diary_entry', 'advance', 'cnr'):
        return JsonResponse({'ok': False, 'error': 'Invalid action'}, status=400)

    user = profile.user
    user_name = user.get_full_name() or user.username
    today = timezone.localtime(timezone.now()).date()

    with transaction.atomic():
        if update_id is not None:
            _, created = TelegramUpdate.objects.get_or_create(update_id=int(update_id))
            if not created:
                return JsonResponse({'ok': True, 'duplicate': True})

        if action == 'cnr':
            cnr = (payload.get('cnr') or '').strip().upper()
            if not cnr or len(cnr) != 16:
                return JsonResponse({'ok': False, 'error': 'Invalid CNR (must be 16 characters).'}, status=400)

            case = None
            if case_id:
                case = Case.objects.filter(id=case_id).first()
            if not case:
                case = Case.objects.filter(cnr=cnr).first()
            if not case:
                ct = (payload.get('case_type') or '').strip()
                cn = _clean_case_number(payload.get('case_number') or '')
                cy = payload.get('case_year')
                if ct and cn and cy:
                    case = Case.objects.filter(case_type__iexact=ct, case_number=cn, case_year=cy).first()

            if not case:
                return JsonResponse({
                    'ok': True,
                    'matched': False,
                    'cnr': cnr,
                    'case_display': None,
                    'message': f'CNR {cnr} received, but could not auto-match to a case. An admin can associate it via the website.',
                })

            case.cnr = cnr
            case.ecourts_status = 'unsupported' if case.court in CONSUMER_COURTS else 'pending'
            case.save(update_fields=['cnr', 'ecourts_status'])
            case_display = f"{case.case_type}/{case.case_number}/{case.case_year}"
            return JsonResponse({
                'ok': True,
                'matched': True,
                'cnr': cnr,
                'case_id': case.id,
                'case_display': case_display,
                'message': f'CNR {cnr} saved to case {case_display}.',
            })

        if not case_id:
            return JsonResponse({'ok': False, 'error': 'case_id required'}, status=400)
        try:
            case = Case.objects.get(id=case_id)
        except Case.DoesNotExist:
            return JsonResponse({'ok': False, 'error': 'Case not found'}, status=404)

        next_date = parse_date(payload.get('next_date'))
        if not next_date:
            return JsonResponse({'ok': False, 'error': 'Valid next_date is required.'}, status=400)
        if next_date < today - datetime.timedelta(days=180):
            next_date = next_date.replace(year=today.year)

        biz_text = (payload.get('business') or '').strip()
        stage_text = (payload.get('stage') or '').strip()
        mediation_next_date = parse_date(payload.get('mediation_next_date'))
        if mediation_next_date and mediation_next_date < today - datetime.timedelta(days=180):
            mediation_next_date = mediation_next_date.replace(year=today.year)

        case_display = f"{case.case_type}/{case.case_number}/{case.case_year}"

        if action == 'advance':
            last_entry = case.diary_entries.order_by('-next_date').first()
            if not last_entry:
                return JsonResponse({'ok': False, 'error': f'No previous entry found for {case_display} to advance.'}, status=404)

            last_entry.next_date = next_date
            if biz_text:
                last_entry.business = biz_text
            if stage_text:
                last_entry.stage = stage_text
            last_entry.advocate = user
            last_entry._skip_summary_update = True
            last_entry.save()

            if case.mediation_status in (MediationStatus.REFERRED, MediationStatus.ONGOING):
                case.mediation_next_date = next_date
                case.save(update_fields=['mediation_next_date'])

            if mediation_next_date:
                last_med = case.diary_entries.filter(
                    entry_type__in=['mediation', 'mediation_start']
                ).order_by('-next_date').first()
                if last_med:
                    last_med.next_date = mediation_next_date
                    last_med._skip_summary_update = True
                    last_med.save()
                case.mediation_status = MediationStatus.REFERRED
                case.mediation_next_date = mediation_next_date
                case.save(update_fields=['mediation_status', 'mediation_next_date'])

            return JsonResponse({
                'ok': True,
                'entry_id': last_entry.id,
                'case_id': case.id,
                'case_display': case_display,
                'party_1': case.party_1,
                'party_2': case.party_2,
                'next_date': last_entry.next_date.strftime('%d-%m-%Y'),
                'business': last_entry.business,
                'stage': last_entry.stage,
                'user_name': user_name,
            })

        # action == 'diary_entry'
        previous_date = parse_date(payload.get('previous_date'))
        if previous_date:
            if previous_date < today - datetime.timedelta(days=180):
                previous_date = previous_date.replace(year=today.year)
            if previous_date > today or previous_date == next_date:
                previous_date = None
        if not previous_date:
            last_entry = case.diary_entries.order_by('-next_date').first()
            previous_date = last_entry.next_date if last_entry else today
            if previous_date > today:
                previous_date = today

        is_mediation = bool(payload.get('is_mediation'))
        common_extra = dict(
            representing=case.representing,
            representing_parties=case.representing_parties,
            party_1_total=case.party_1_total,
            party_2_total=case.party_2_total,
        )
        dual_mediation = False

        if mediation_next_date and not is_mediation:
            case.mediation_status = MediationStatus.REFERRED
            case.mediation_next_date = mediation_next_date
            case.mediation_referred_date = previous_date or today
            case.save(update_fields=['mediation_status', 'mediation_next_date', 'mediation_referred_date'])

            _upsert_entry_no_llm(
                case, 'mediation_start', previous_date, user, biz_text, 'Mediation Started',
                mediation_next_date,
                court='Karnataka Mediation Centre',
                court_hall='Mediation',
                floor=0,
                case_number_display=case_display,
                **common_extra,
            )
            entry = _upsert_entry_no_llm(
                case, 'business', previous_date, user, biz_text, stage_text,
                next_date,
                court=COURT_LABELS.get(case.court, case.court),
                court_hall=case.court_hall,
                floor=case.floor,
                case_number_display=case_display,
                **common_extra,
            )
            dual_mediation = True
        elif is_mediation:
            case.mediation_status = MediationStatus.REFERRED
            case.mediation_next_date = next_date
            case.save(update_fields=['mediation_status', 'mediation_next_date'])
            entry = _upsert_entry_no_llm(
                case, 'mediation', previous_date, user, biz_text, stage_text,
                next_date,
                court='Karnataka Mediation Centre',
                court_hall='Mediation',
                floor=0,
                case_number_display=case_display,
                **common_extra,
            )
        else:
            if case.mediation_status == MediationStatus.REFERRED:
                case.mediation_status = MediationStatus.ONGOING
                case.mediation_next_date = next_date
                case.save(update_fields=['mediation_status', 'mediation_next_date'])
            elif case.mediation_status == MediationStatus.ONGOING:
                case.mediation_next_date = next_date
                case.save(update_fields=['mediation_next_date'])
            entry = _upsert_entry_no_llm(
                case, 'business', previous_date, user, biz_text, stage_text,
                next_date,
                court=COURT_LABELS.get(case.court, case.court),
                court_hall=case.court_hall,
                floor=case.floor,
                case_number_display=case_display,
                **common_extra,
            )

        return JsonResponse({
            'ok': True,
            'entry_id': entry.id,
            'case_id': case.id,
            'case_display': case_display,
            'party_1': case.party_1,
            'party_2': case.party_2,
            'previous_date': entry.previous_date.strftime('%d-%m-%Y'),
            'next_date': entry.next_date.strftime('%d-%m-%Y'),
            'business': entry.business,
            'stage': entry.stage,
            'is_mediation': is_mediation,
            'dual_mediation': dual_mediation,
            'mediation_next_date': mediation_next_date.strftime('%d-%m-%Y') if dual_mediation and mediation_next_date else None,
            'user_name': user_name,
        })


@csrf_exempt
@require_POST
def telegram_create_reminder(request):
    from .telegram_bot_ai import parse_date

    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    chat_id = str(body.get('chat_id') or '').strip()
    if not UserProfile.objects.filter(telegram_chat_id=chat_id).exists():
        return JsonResponse({'ok': False, 'error': 'Telegram user not linked'}, status=403)

    entry_id = body.get('diary_entry_id')
    task = (body.get('task') or '').strip()
    frequency = (body.get('frequency') or 'daily').strip()
    ramp_up = bool(body.get('ramp_up', False))
    start_on = parse_date(body.get('start_on')) or timezone.localtime(timezone.now()).date()

    if frequency not in dict(ReminderFrequency.choices):
        frequency = ReminderFrequency.DAILY
    if not entry_id or not task:
        return JsonResponse({'ok': False, 'error': 'diary_entry_id and task required'}, status=400)

    try:
        entry = DiaryEntry.objects.get(id=entry_id)
    except DiaryEntry.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Diary entry not found'}, status=404)

    reminder = Reminder.objects.create(
        diary_entry=entry,
        task=task[:300],
        start_on=start_on,
        frequency=frequency,
        ramp_up=ramp_up,
    )
    return JsonResponse({
        'ok': True,
        'reminder_id': reminder.id,
        'task': reminder.task,
        'frequency_label': reminder.get_frequency_display(),
        'ramp_up': reminder.ramp_up,
        'start_on': reminder.start_on.strftime('%d-%m-%Y'),
    })


@csrf_exempt
@require_POST
def telegram_due_reminders(request):
    from main.management.commands.send_reminders import (
        is_auto_time, is_reminder_due_today, format_reminder_message,
    )

    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, TypeError, ValueError):
        body = {}

    force = bool(body.get('force', False))
    if not force and not is_auto_time():
        return JsonResponse({'ok': True, 'skipped': True, 'messages': []})

    today = timezone.localtime(timezone.now()).date()
    reminders = Reminder.objects.select_related(
        'diary_entry__case', 'diary_entry__advocate'
    ).filter(completed=False)

    messages_out = []
    for reminder in reminders:
        if is_reminder_due_today(reminder, today):
            messages_out.append({
                'reminder_id': reminder.id,
                'text': format_reminder_message(reminder),
            })

    return JsonResponse({
        'ok': True,
        'skipped': False,
        'messages': messages_out,
    })


@csrf_exempt
@require_POST
def telegram_mark_reminders_sent(request):
    resp = _check_token(request)
    if resp:
        return resp

    try:
        body = json.loads(request.body)
        ids = body.get('ids', [])
    except (json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    if not ids:
        return JsonResponse({'ok': True, 'count': 0})

    updated = Reminder.objects.filter(id__in=ids).update(last_sent_at=timezone.now())
    return JsonResponse({'ok': True, 'count': updated})
