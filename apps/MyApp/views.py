import os
import re
import uuid
import json
import time
import hmac
import html
import hashlib
import secrets
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from datetime import datetime, timezone as dt_timezone, timedelta
from html.parser import HTMLParser
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.core.cache import cache
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.http import JsonResponse, HttpResponse, FileResponse
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.contrib import messages
import threading
from django.db import transaction, IntegrityError
from django.db.models import Q, Count, Sum, F, Value, Subquery, OuterRef, DecimalField, RestrictedError, ProtectedError
from django.db.models.functions import Coalesce
from django.conf import settings
from django.core.paginator import Paginator

from .models import (
    Branch, AcademicSession, Student, StudentAdmission,
    FeePlan, Installment, Payment, Expense, ExpenseCategory, ExpenseAttachment,
    ExtraChargeCategory, StudentExtraCharge, ExtraChargePaymentAllocation,
    Course, User, SystemSetting, HealthLog, NotificationLog,
    PaymentAllocation, FeeDiscount, PreviousSessionDue, ReceiptCounter,
    RolePermission,
    WebsiteInquiry, InquiryFollowUp, WebsiteBanner, WebsiteTopper,
    WebsiteNotification, WebsiteNotificationDocument,
    WebsiteBatchCard, WebsiteGalleryCategory, WebsiteGalleryItem, WebsitePageMeta, WebsiteCampus
)
from .auth_utils import (
    hash_password, verify_password, get_license_status,
    generate_and_send_developer_otp, verify_developer_otp,
    AUTHORIZED_DEVELOPER_EMAIL, invalidate_license_cache,
    get_user_permissions, has_permission, invalidate_permissions_cache,
    DEFAULT_BRANCH_MANAGER_PERMISSIONS
)
from .context_processors import (
    invalidate_global_context_cache,
    get_cached_settings_dict,
    get_branch_branding,
    sanitize_settings_for_context,
    resolve_media_disk_path,
    resolve_master_logo_context,
    get_logo_mime_type,
)
from .middleware import compute_session_user_fingerprint
from .whatsapp import (
    format_whatsapp_number, generate_whatsapp_url,
    build_receipt_whatsapp_message, build_fee_reminder_whatsapp_message,
    build_admission_whatsapp_message, build_general_notice_whatsapp_message,
    dispatch_whatsapp_message
)
from .dues_export import export_dues_to_excel, export_dues_to_pdf
from .expenses_export import export_expenses_to_excel, export_expenses_to_pdf
from .students_export import export_students_to_excel, export_students_to_pdf
from .payments_export import export_payments_to_excel, export_payments_to_pdf
import calendar
from .reports_export import (
    export_session_audit_excel,
    export_session_audit_pdf,
    export_payment_modes_excel,
    export_payment_modes_pdf,
    export_expense_categories_excel,
    export_expense_categories_pdf,
    export_statement_excel,
    export_statement_pdf,
    export_extra_charges_report_excel,
    export_extra_charges_report_pdf,
)
from .student_ledger_service import build_student_ledger_payload
from .student_ledger_export import export_student_ledger_pdf, export_student_ledger_excel
from .user_report_export import export_user_report_excel, export_user_report_pdf
from .backup_service import (
    get_storage_paths, get_dir_stats, format_bytes,
    create_full_backup_snapshot, execute_restore_from_file,
    list_backups, delete_backup,
)
from .cache_utils import (
    safe_cache_get,
    safe_cache_set,
    build_cache_key,
    invalidate_financial_cache,
    invalidate_student_cache,
    invalidate_all_app_cache,
    TTL_DASHBOARD,
    TTL_REPORTS,
    TTL_DUES,
    TTL_STUDENTS,
    TTL_SEARCH,
    TTL_PUBLIC,
)
from .captcha_utils import (
    VALID_CAPTCHA_SCOPES,
    generate_captcha_challenge,
    verify_captcha_submission,
)

SYSTEM_ADMIN_ROLES = {'CLASS_OWNER', 'DEVELOPER', 'SUPER_ADMIN'}
MONEY_QUANTUM = Decimal('0.01')
MONEY_ZERO = Decimal('0.00')
MONEY_MAX = Decimal('9999999999.99')
VALID_PAYMENT_MODES = {'CASH', 'UPI', 'BANK_TRANSFER', 'CHEQUE', 'OTHER'}


class _ValidationAbort(Exception):
    """Internal control-flow exception to abort atomic transactions cleanly on validation failure."""


ALLOWED_PHOTO_EXTS = ('.jpg', '.jpeg', '.png', '.webp')
ALLOWED_LOGO_EXTS = ('.png', '.jpg', '.jpeg', '.webp')
ALLOWED_ATTACHMENT_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.pdf')
ALLOWED_NOTICE_DOC_EXTS = ('.pdf', '.jpg', '.jpeg', '.png', '.webp', '.doc', '.docx', '.xls', '.xlsx', '.txt')


def _resolve_current_user(request):
    """Returns active authenticated User attached to request/session, or None."""
    current_user = getattr(request, 'current_user', None)
    if current_user and getattr(current_user, 'is_active', False):
        return current_user
    user_id = request.session.get('user_id') if hasattr(request, 'session') else None
    if user_id:
        user_obj = User.objects.filter(id=user_id, is_active=True).first()
        request.current_user = user_obj
        return user_obj
    return None


def _get_client_ip(request) -> str:
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    if xff:
        return xff.split(',')[0].strip()
    return (request.META.get('REMOTE_ADDR') or 'unknown').strip()


def _client_ip_rate_limit(request, bucket: str, limit: int, window_seconds: int) -> bool:
    """Returns True if allowed, False if caller exceeded rate limit."""
    client_ip = _get_client_ip(request)
    cache_key = f"rl:{bucket}:{hashlib.sha256(client_ip.encode('utf-8')).hexdigest()[:24]}"
    try:
        added = cache.add(cache_key, 1, timeout=window_seconds)
        if added:
            return True
        count = cache.incr(cache_key)
        return count <= limit
    except Exception:
        cur = safe_cache_get(cache_key) or 0
        if cur >= limit:
            return False
        safe_cache_set(cache_key, cur + 1, window_seconds)
        return True


class _RichTextAllowlistSanitizer(HTMLParser):
    ALLOWED_TAGS = {
        'p', 'br', 'strong', 'b', 'em', 'i', 'u', 's',
        'ul', 'ol', 'li', 'blockquote', 'pre', 'code',
        'h1', 'h2', 'h3', 'h4', 'a', 'span', 'div',
    }
    VOID_TAGS = {'br'}
    DROP_CONTENT_TAGS = {'script', 'style', 'iframe', 'object', 'embed', 'svg', 'form', 'math'}
    SAFE_CLASS_RE = re.compile(r'^[a-zA-Z0-9_\-\s]+$')

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self._out = []
        self._stack = []
        self._drop_depth = 0

    @staticmethod
    def _is_safe_href(val: str) -> bool:
        cleaned = (val or '').strip()
        if not cleaned:
            return False
        if cleaned.startswith(('/', '#')):
            return not cleaned.startswith('//')
        parsed = urlparse(cleaned)
        return parsed.scheme.lower() in ('http', 'https', 'mailto', 'tel')

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        if tag_l in self.DROP_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth > 0 or tag_l not in self.ALLOWED_TAGS:
            return

        safe_attrs = []
        has_blank_target = False
        for k, v in attrs:
            kl = (k or '').lower()
            if kl.startswith('on') or v is None:
                continue
            val = str(v).strip()
            if tag_l == 'a' and kl == 'href' and self._is_safe_href(val):
                safe_attrs.append(('href', val))
            elif tag_l == 'a' and kl == 'target' and val in ('_blank', '_self'):
                safe_attrs.append(('target', val))
                if val == '_blank':
                    has_blank_target = True
            elif kl == 'class' and self.SAFE_CLASS_RE.match(val):
                safe_attrs.append(('class', val))

        if tag_l == 'a' and has_blank_target:
            safe_attrs.append(('rel', 'noopener noreferrer'))

        attr_str = ''.join(f' {ak}="{html.escape(av, quote=True)}"' for ak, av in safe_attrs)
        self._out.append(f'<{tag_l}{attr_str}>')
        if tag_l not in self.VOID_TAGS:
            self._stack.append(tag_l)

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if tag_l in self.DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0 or tag_l not in self.ALLOWED_TAGS or tag_l in self.VOID_TAGS:
            return
        if tag_l in self._stack:
            while self._stack:
                top = self._stack.pop()
                self._out.append(f'</{top}>')
                if top == tag_l:
                    break

    def handle_data(self, data):
        if self._drop_depth == 0:
            self._out.append(html.escape(data, quote=False))

    def handle_entityref(self, name):
        if self._drop_depth == 0:
            self._out.append(f'&{html.escape(name, quote=False)};')

    def handle_charref(self, name):
        if self._drop_depth == 0:
            self._out.append(f'&#{html.escape(name, quote=False)};')

    def get_sanitized(self) -> str:
        while self._stack:
            self._out.append(f'</{self._stack.pop()}>')
        return ''.join(self._out)


def _sanitize_rich_html(raw_html: str) -> str:
    """Strips dangerous tags/attributes/scripts while keeping Quill rich-text markup."""
    if not raw_html:
        return ''
    parser = _RichTextAllowlistSanitizer()
    parser.feed(str(raw_html))
    parser.close()
    return parser.get_sanitized()


def _session_end_dt(session_obj):
    """Returns inclusive local end-of-day datetime (23:59:59.999999) for a session's end_date."""
    if not session_obj or not session_obj.end_date:
        return None
    end_dt = session_obj.end_date
    if hasattr(end_dt, 'hour'):
        local_end = timezone.localtime(end_dt) if timezone.is_aware(end_dt) else end_dt
        if local_end.hour == 0 and local_end.minute == 0 and local_end.second == 0:
            local_end = local_end.replace(hour=23, minute=59, second=59, microsecond=999999)
        return timezone.make_aware(local_end) if timezone.is_naive(local_end) else local_end
    return timezone.make_aware(datetime.combine(end_dt, datetime.max.time()))


def _build_students_directory_rows(adm_ids, session_id):
    """Builds enriched student directory row dicts in bounded chunks to avoid DB IN-clause limits."""
    if not adm_ids:
        return []
    ordered_adms = []
    chunk_size = 900
    for i in range(0, len(adm_ids), chunk_size):
        chunk_ids = adm_ids[i:i + chunk_size]
        chunk_qs = StudentAdmission.objects.filter(id__in=chunk_ids).select_related(
            'student', 'branch', 'session', 'fee_plan'
        ).prefetch_related(
            'payments',
            'fee_plan__installments',
            'fee_plan__installments__allocations__payment',
            'student__previous_dues',
            'student__extra_charges',
            'student__extra_charges__category',
            'student__extra_charges__branch',
            'student__extra_charges__session',
            'student__admissions__branch',
            'student__admissions__session',
            'student__admissions__fee_plan',
            'student__admissions__payments',
        )
        chunk_map = {adm.id: adm for adm in chunk_qs}
        for aid in chunk_ids:
            if aid in chunk_map:
                ordered_adms.append(chunk_map[aid])

    rows = []
    for adm in ordered_adms:
        st = adm.student
        plan = getattr(adm, 'fee_plan', None)
        tuition_tot = plan.net_payable if plan else MONEY_ZERO
        tuition_pd = sum((p.tuition_amount for p in adm.payments.all() if not p.is_reversed), MONEY_ZERO)
        tuition_pen = max(MONEY_ZERO, tuition_tot - tuition_pd)

        st_all_admissions = sorted(st.admissions.all(), key=lambda a: a.created_at, reverse=True)
        is_latest_adm = bool(st_all_admissions and st_all_admissions[0].id == adm.id)
        by_adm_ex, unass_ex, all_ex = _partition_student_extra_charges(st, st_all_admissions)
        adm_ex_charges = list(by_adm_ex.get(adm.id, [])) + (list(unass_ex) if is_latest_adm else [])
        ex_tot, ex_pd, ex_pen = _sum_extra_charges(adm_ex_charges)
        _, _, all_ex_pending = _sum_extra_charges(all_ex)

        tot_fees = tuition_tot + ex_tot
        pd_fees = tuition_pd + ex_pd
        pen_fees = tuition_pen + ex_pen

        if adm.session_id and session_id != 'ALL':
            prev_dues_list = [d for d in st.previous_dues.all() if d.current_session_id == adm.session_id]
        else:
            prev_dues_list = list(st.previous_dues.all())
        prev_dues = sum((max(MONEY_ZERO, d.outstanding_amount - d.collected_amount) for d in prev_dues_list), MONEY_ZERO)

        ov_pending = sum(
            (max(MONEY_ZERO, (a.fee_plan.net_payable if hasattr(a, 'fee_plan') and a.fee_plan else MONEY_ZERO) - sum((p.tuition_amount for p in a.payments.all() if not p.is_reversed), MONEY_ZERO))
            for a in st_all_admissions),
            MONEY_ZERO
        ) + sum((max(MONEY_ZERO, d.outstanding_amount - d.collected_amount) for d in st.previous_dues.all()), MONEY_ZERO) + all_ex_pending

        if pen_fees <= 0 and tot_fees > 0:
            calc_fee_status = 'PAID'
        elif pd_fees > 0 and pen_fees > 0:
            calc_fee_status = 'PARTIAL'
        elif pd_fees == 0 and tot_fees > 0:
            calc_fee_status = 'UNPAID'
        else:
            calc_fee_status = 'PAID'

        next_due_date = None
        due_status = 'PAID'
        if tuition_pen > 0 and plan and plan.installments.all():
            for inst in plan.installments.all():
                inst_paid = sum(a.allocated_amount for a in inst.allocations.all() if not a.payment.is_reversed)
                if inst.amount_due > inst_paid:
                    next_due_date = inst.due_date
                    due_status = inst.status
                    break
        elif ex_pen > 0:
            due_status = 'PARTIAL' if ex_pd > 0 else 'OVERDUE'

        rows.append({
            'admission': adm,
            'student': st,
            'total_fees': tot_fees,
            'paid_fees': pd_fees,
            'pending_fees': pen_fees,
            'tuition_total': tuition_tot,
            'tuition_paid': tuition_pd,
            'tuition_pending': tuition_pen,
            'extra_total': ex_tot,
            'extra_paid': ex_pd,
            'extra_pending': ex_pen,
            'previous_dues': prev_dues,
            'overall_pending': ov_pending,
            'fee_status': calc_fee_status,
            'next_due_date': next_due_date,
            'due_status': due_status,
        })
    return rows


def _delete_media_file_by_url(media_url: str, *, defer_commit: bool = False):
    """Safely removes a local /media/... file within MEDIA_ROOT (never deletes outside root)."""
    if not media_url:
        return
    url_str = str(media_url).strip()
    if '/media/' not in url_str:
        return
    idx = url_str.find('/media/')
    rel_part = url_str[idx + len('/media/'):].lstrip('/\\')
    if not rel_part or '..' in rel_part.replace('\\', '/').split('/'):
        return
    media_root_real = os.path.realpath(str(settings.MEDIA_ROOT))
    candidate_real = os.path.realpath(os.path.join(media_root_real, rel_part.replace('/', os.sep)))
    try:
        if os.path.commonpath([media_root_real, candidate_real]) != media_root_real:
            return
    except ValueError:
        return
    if candidate_real == media_root_real:
        return

    def _do_unlink():
        try:
            if os.path.isfile(candidate_real):
                os.remove(candidate_real)
        except Exception:
            pass

    if defer_commit and transaction.get_connection().in_atomic_block:
        transaction.on_commit(_do_unlink)
    else:
        _do_unlink()


def _save_validated_image_upload(
    file_obj,
    *,
    subdir: str,
    filename_prefix: str,
    allowed_exts=ALLOWED_PHOTO_EXTS,
    max_bytes: int = 5 * 1024 * 1024,
    max_dim=None,
    generate_thumb: bool = False,
    thumb_subdir: str = None,
    thumb_dim=(480, 320),
    quality: int = 90,
):
    """Validates uploaded image with Pillow (rejects SVGs/non-images) and re-encodes safely."""
    from PIL import Image, ImageOps

    if not file_obj:
        raise ValueError("No image file was provided.")
    ext = os.path.splitext(getattr(file_obj, 'name', '') or '')[1].lower()
    if ext not in allowed_exts:
        allowed_str = ", ".join(allowed_exts)
        raise ValueError(f"Unsupported image format. Allowed formats: {allowed_str}.")
    if getattr(file_obj, 'size', 0) <= 0 or file_obj.size > max_bytes:
        max_mb = max(1, max_bytes // (1024 * 1024))
        raise ValueError(f"Image file size must be between 1 byte and {max_mb} MB.")

    try:
        file_obj.seek(0)
        verify_img = Image.open(file_obj)
        verify_img.verify()
        file_obj.seek(0)
        img = Image.open(file_obj)
        img.load()
    except Exception as exc:
        raise ValueError("Invalid or corrupted image file.") from exc

    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass

    if max_dim:
        w, h = img.size
        if isinstance(max_dim, tuple):
            if w > max_dim[0] or h > max_dim[1]:
                img.thumbnail(max_dim, Image.Resampling.LANCZOS)
        elif w > max_dim or h > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    output_format = 'JPEG'
    save_ext = '.jpg'
    if ext == '.webp':
        output_format = 'WEBP'
        save_ext = '.webp'
    elif ext == '.png':
        output_format = 'PNG'
        save_ext = '.png'
    else:
        if img.mode in ('RGBA', 'LA', 'P'):
            background = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            background.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
            img = background
        elif img.mode != 'RGB':
            img = img.convert('RGB')

    clean_subdir = subdir.strip('/\\').replace('\\', '/')
    target_dir = os.path.join(str(settings.MEDIA_ROOT), clean_subdir.replace('/', os.sep))
    os.makedirs(target_dir, exist_ok=True)

    token = f"{filename_prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
    filename = f"{token}{save_ext}"
    dest_path = os.path.join(target_dir, filename)

    if output_format == 'JPEG':
        img.save(dest_path, format='JPEG', quality=quality, optimize=True, progressive=True)
    elif output_format == 'WEBP':
        img.save(dest_path, format='WEBP', quality=quality, method=6)
    else:
        img.save(dest_path, format='PNG', optimize=True)

    main_url = f"/media/{clean_subdir}/{filename}"
    thumb_url = None
    if generate_thumb:
        t_sub = (thumb_subdir or f"{clean_subdir}/thumbnails").strip('/\\').replace('\\', '/')
        t_dir = os.path.join(str(settings.MEDIA_ROOT), t_sub.replace('/', os.sep))
        os.makedirs(t_dir, exist_ok=True)
        thumb_img = img.copy()
        thumb_img.thumbnail(thumb_dim, Image.Resampling.LANCZOS)
        t_filename = f"thumb_{token}{save_ext}"
        t_dest = os.path.join(t_dir, t_filename)
        if output_format == 'JPEG':
            thumb_img.save(t_dest, format='JPEG', quality=80, optimize=True)
        elif output_format == 'WEBP':
            thumb_img.save(t_dest, format='WEBP', quality=80)
        else:
            thumb_img.save(t_dest, format='PNG', optimize=True)
        thumb_url = f"/media/{t_sub}/{t_filename}"

    return main_url, thumb_url


def _validate_uploaded_document(file_obj, *, allowed_exts=ALLOWED_ATTACHMENT_EXTS, max_bytes: int = 10 * 1024 * 1024):
    """Validates uploaded PDF/image/document magic bytes and size."""
    if not file_obj:
        raise ValueError("No attachment file provided.")
    orig_name = os.path.basename(getattr(file_obj, 'name', '') or '')
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in allowed_exts:
        raise ValueError(f"Unsupported file type '{ext or 'unknown'}'. Allowed: {', '.join(allowed_exts)}")
    if getattr(file_obj, 'size', 0) <= 0 or file_obj.size > max_bytes:
        max_mb = max(1, max_bytes // (1024 * 1024))
        raise ValueError(f"File '{orig_name}' must be between 1 byte and {max_mb} MB.")

    file_obj.seek(0)
    if ext == '.pdf':
        header = file_obj.read(8)
        file_obj.seek(0)
        if not header.startswith(b'%PDF-'):
            raise ValueError(f"File '{orig_name}' is not a valid PDF document.")
    elif ext in ('.jpg', '.jpeg', '.png', '.webp'):
        from PIL import Image
        try:
            img = Image.open(file_obj)
            img.verify()
            file_obj.seek(0)
        except Exception as exc:
            raise ValueError(f"File '{orig_name}' is not a valid image.") from exc
    else:
        header = file_obj.read(512)
        file_obj.seek(0)
        if ext in ('.docx', '.xlsx') and not header.startswith(b'PK'):
            raise ValueError(f"File '{orig_name}' is not a valid Office document.")
        if ext in ('.doc', '.xls') and not header.startswith(b'\xd0\xcf\x11\xe0'):
            raise ValueError(f"File '{orig_name}' is not a valid legacy Office document.")
        if b'\x00' in header and ext == '.txt':
            raise ValueError(f"File '{orig_name}' is not valid plain text.")
    return ext, orig_name


def _save_validated_document_upload(file_obj, *, subdir='attachments', filename_prefix='bill', allowed_exts=ALLOWED_ATTACHMENT_EXTS, max_bytes: int = 10 * 1024 * 1024):
    """Validates and stores an attachment or PDF under MEDIA_ROOT safely."""
    ext, orig_name = _validate_uploaded_document(file_obj, allowed_exts=allowed_exts, max_bytes=max_bytes)
    if ext in ('.jpg', '.jpeg', '.png', '.webp'):
        img_url, _ = _save_validated_image_upload(
            file_obj,
            subdir=subdir,
            filename_prefix=filename_prefix,
            allowed_exts=('.jpg', '.jpeg', '.png', '.webp'),
            max_bytes=max_bytes,
            max_dim=1920,
            generate_thumb=False,
        )
        return img_url, orig_name

    clean_subdir = subdir.strip('/\\').replace('\\', '/')
    target_dir = os.path.join(str(settings.MEDIA_ROOT), clean_subdir.replace('/', os.sep))
    os.makedirs(target_dir, exist_ok=True)
    safe_name = f"{filename_prefix}-{uuid.uuid4()}-{int(time.time())}{ext}"
    dest_path = os.path.join(target_dir, safe_name)
    file_obj.seek(0)
    with open(dest_path, 'wb+') as dest:
        for chunk in file_obj.chunks():
            dest.write(chunk)
    return f"/media/{clean_subdir}/{safe_name}", orig_name


def parse_non_negative_money(raw_value, *, default=MONEY_ZERO, allow_blank=True):
    """Parse a form money value without accepting malformed or negative input."""
    value = '' if raw_value is None else str(raw_value).strip()
    if not value:
        if allow_blank:
            return default
        raise ValueError('A monetary amount is required.')
    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError('Enter a valid monetary amount.')
    if not amount.is_finite() or amount < 0:
        raise ValueError('Monetary amounts cannot be negative.')
    if amount > MONEY_MAX:
        raise ValueError('Monetary amount exceeds the maximum allowed limit.')
    return amount.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def parse_form_date(value, *, default=None):
    """Parse a date-only form value into an aware midnight datetime."""
    value = (value or '').strip()
    if not value:
        return default
    if len(value) > 10 and ' ' in value:
        value = value.split(' ')[0]
    elif len(value) > 10 and 'T' in value:
        value = value.split('T')[0]

    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%Y/%m/%d', '%d/%m/%Y'):
        try:
            return timezone.make_aware(datetime.strptime(value, fmt))
        except (TypeError, ValueError):
            continue
    raise ValueError('Enter a valid date in YYYY-MM-DD or DD-MM-YYYY format.')


def _format_extra_charge_label(charge) -> str:
    """Return a consistent human-readable label for a StudentExtraCharge item."""
    if not charge:
        return 'Extra Charge'
    cat_name = charge.category.name if getattr(charge, 'category', None) else 'Extra Charge'
    title = (charge.title or '').strip()
    return f"{cat_name} — {title}" if title else cat_name


def _partition_student_extra_charges(student, admissions_list=None, charges_iter=None):
    """
    Partition a student's StudentExtraCharge rows deterministically across admissions
    (matching admission_id first, then session_id) plus an unassigned bucket so every
    charge is counted exactly once across session and lifetime totals.
    """
    if admissions_list is None:
        admissions_list = list(student.admissions.select_related('branch', 'session', 'fee_plan').all()) if student else []
    if charges_iter is None:
        charges_iter = list(
            student.extra_charges.select_related('category', 'admission', 'session', 'branch', 'created_by')
            .order_by('-charge_date', '-created_at')
        ) if student else []
    else:
        charges_iter = list(charges_iter)

    adm_ids_set = {a.id for a in admissions_list}
    session_to_adm = {}
    for a in sorted(admissions_list, key=lambda x: (not x.is_active,)):
        if a.session_id and a.session_id not in session_to_adm:
            session_to_adm[a.session_id] = a.id

    by_adm = {a.id: [] for a in admissions_list}
    unassigned = []
    for ch in charges_iter:
        if ch.admission_id and ch.admission_id in adm_ids_set:
            by_adm[ch.admission_id].append(ch)
        elif ch.session_id and ch.session_id in session_to_adm:
            by_adm[session_to_adm[ch.session_id]].append(ch)
        else:
            unassigned.append(ch)
    return by_adm, unassigned, charges_iter


def _sum_extra_charges(charges):
    """Return (total_amount, total_paid, total_pending) Decimals for an iterable of StudentExtraCharge."""
    tot = MONEY_ZERO
    paid = MONEY_ZERO
    pend = MONEY_ZERO
    for ch in charges:
        amt = ch.amount or MONEY_ZERO
        p = ch.paid_amount or MONEY_ZERO
        tot += amt
        paid += p
        pend += max(MONEY_ZERO, amt - p)
    return tot, paid, pend


REPORT_HEAD_CHOICES = ('COMBINED', 'TUITION', 'EXTRA')


def normalize_report_head(raw_val, *, allow_split_combined=False):
    """
    Normalize report head filter values consistently across Reports Suite,
    Day Book, User Audit, Dues Register, and Receipts History.
    """
    val = str(raw_val or '').strip().upper()
    if val in ('TUITION', 'TUITION_ONLY', 'FEE_PLAN', 'INSTALLMENT'):
        return 'TUITION'
    if val in ('EXTRA', 'EXTRA_ONLY', 'EXTRA_CHARGE', 'EXTRA_CHARGES', 'ADDON', 'ADDONS'):
        return 'EXTRA'
    if allow_split_combined and val == 'MIXED':
        return 'MIXED'
    if val in ('COMBINED', 'ALL', ''):
        return 'COMBINED'
    return 'COMBINED'


def _split_payment_by_head(payment, report_head='COMBINED'):
    """
    Classify a Payment into TUITION / EXTRA / COMBINED and compute head-scoped amounts
    plus human-readable extra charge item tags from prefetched allocations.
    """
    total = payment.total_amount or MONEY_ZERO
    extra_part = payment.extra_charge_amount or MONEY_ZERO
    tuition_part = max(MONEY_ZERO, total - extra_part)

    if tuition_part > MONEY_ZERO and extra_part > MONEY_ZERO:
        head_type = 'COMBINED'
        head_label = 'Combined (Tuition + Extra)'
    elif extra_part > MONEY_ZERO:
        head_type = 'EXTRA'
        head_label = 'Extra Add-on'
    else:
        head_type = 'TUITION'
        head_label = 'Tuition Fee'

    alloc_labels = []
    try:
        for alloc in payment.extra_charge_allocations.all():
            lbl = getattr(alloc, 'display_label', None) or (alloc.charge_label or '').strip()
            if lbl and lbl not in alloc_labels:
                alloc_labels.append(lbl)
    except Exception:
        alloc_labels = []
    extra_items_summary = ', '.join(alloc_labels)
    if not extra_items_summary and extra_part > MONEY_ZERO:
        extra_items_summary = 'Extra Charge Add-on'

    norm_head = normalize_report_head(report_head)
    if norm_head == 'TUITION':
        matches = tuition_part > MONEY_ZERO
        eff_amt = tuition_part
    elif norm_head == 'EXTRA':
        matches = extra_part > MONEY_ZERO
        eff_amt = extra_part
    else:
        matches = True
        eff_amt = total

    return {
        'head_type': head_type,
        'head_label': head_label,
        'tuition_amount': tuition_part,
        'extra_amount': extra_part,
        'total_amount': total,
        'effective_amount': eff_amt,
        'extra_items_summary': extra_items_summary,
        'matches_head': matches,
    }


def _get_scoped_extra_charges_data(
    *,
    branch_id='ALL',
    session_id='ALL',
    target_session=None,
    status_filter='ALL',
    category_id='ALL',
    allowed_branch_ids=None,
):
    """
    Aggregate StudentExtraCharge commitments, collections (receipted + legacy),
    pending dues, category breakdowns, branch/standard rollups, and itemized ledger
    rows under exact branch + session scoping.
    """
    qs = StudentExtraCharge.objects.select_related(
        'student', 'admission', 'branch', 'session', 'category', 'created_by'
    ).prefetch_related('payment_allocations__payment').order_by('-charge_date', '-created_at')

    if branch_id and branch_id != 'ALL':
        qs = qs.filter(branch_id=branch_id)
    elif allowed_branch_ids is not None:
        qs = qs.filter(branch_id__in=list(allowed_branch_ids))

    if target_session is not None:
        qs = qs.filter(Q(session=target_session) | Q(admission__session=target_session))
    elif session_id and session_id != 'ALL':
        qs = qs.filter(Q(session_id=session_id) | Q(admission__session_id=session_id))

    all_charges = list(qs)

    # Fallback admission standard lookup for unlinked extra charges in scope
    unlinked_stud_ids = {ch.student_id for ch in all_charges if not ch.admission_id and ch.student_id}
    stud_fallback_std = {}
    if unlinked_stud_ids:
        adm_fallback_qs = StudentAdmission.objects.filter(
            student_id__in=unlinked_stud_ids
        ).order_by('-is_active', '-created_at').values_list('student_id', 'session_id', 'standard')
        for st_id, sess_id, std_val in adm_fallback_qs:
            if std_val:
                stud_fallback_std.setdefault((st_id, sess_id), std_val)
                stud_fallback_std.setdefault((st_id, None), std_val)

    total_billed = MONEY_ZERO
    total_paid = MONEY_ZERO
    total_pending = MONEY_ZERO
    total_receipted_paid = MONEY_ZERO
    total_legacy_paid = MONEY_ZERO

    cat_map = {}
    branch_map = {}
    std_map = {}
    monthly_legacy_map = {}
    serialized_items = []
    pending_student_ids = set()
    all_student_ids = set()

    st_filter_norm = str(status_filter or 'ALL').strip().upper()
    cat_filter_norm = str(category_id or 'ALL').strip()

    for ch in all_charges:
        amt = ch.amount or MONEY_ZERO
        paid = ch.paid_amount or MONEY_ZERO
        pend = max(MONEY_ZERO, amt - paid)

        active_allocs = [a for a in ch.payment_allocations.all() if a.payment and not a.payment.is_reversed]
        alloc_paid = sum((a.allocated_amount or MONEY_ZERO for a in active_allocs), MONEY_ZERO)
        legacy_paid = max(MONEY_ZERO, paid - alloc_paid)

        total_billed += amt
        total_paid += paid
        total_pending += pend
        total_receipted_paid += min(paid, alloc_paid)
        total_legacy_paid += legacy_paid
        all_student_ids.add(ch.student_id)
        if pend > MONEY_ZERO:
            pending_student_ids.add(ch.student_id)

        # Category rollup (full scoped dataset so category KPIs stay true)
        c_id = str(ch.category_id or 'uncategorized')
        c_name = ch.category.name if ch.category else 'Other'
        if c_id not in cat_map:
            cat_map[c_id] = {
                'categoryId': c_id,
                'categoryName': c_name,
                'itemCount': 0,
                'studentIds': set(),
                'billedAmount': MONEY_ZERO,
                'paidAmount': MONEY_ZERO,
                'pendingAmount': MONEY_ZERO,
            }
        cat_map[c_id]['itemCount'] += 1
        cat_map[c_id]['studentIds'].add(ch.student_id)
        cat_map[c_id]['billedAmount'] += amt
        cat_map[c_id]['paidAmount'] += paid
        cat_map[c_id]['pendingAmount'] += pend

        # Branch rollup
        b_id = ch.branch_id
        if b_id not in branch_map:
            branch_map[b_id] = {
                'billed': MONEY_ZERO, 'paid': MONEY_ZERO, 'pending': MONEY_ZERO,
                'receipted_paid': MONEY_ZERO, 'legacy_paid': MONEY_ZERO, 'count': 0,
            }
        branch_map[b_id]['billed'] += amt
        branch_map[b_id]['paid'] += paid
        branch_map[b_id]['pending'] += pend
        branch_map[b_id]['receipted_paid'] += min(paid, alloc_paid)
        branch_map[b_id]['legacy_paid'] += legacy_paid
        branch_map[b_id]['count'] += 1

        # Standard / Course rollup
        std_val = (
            ch.admission.standard
            if ch.admission and ch.admission.standard
            else (
                stud_fallback_std.get((ch.student_id, ch.session_id))
                or stud_fallback_std.get((ch.student_id, None))
                or 'General / Add-on'
            )
        )
        if std_val not in std_map:
            std_map[std_val] = {
                'billed': MONEY_ZERO, 'paid': MONEY_ZERO, 'pending': MONEY_ZERO,
                'receipted_paid': MONEY_ZERO, 'legacy_paid': MONEY_ZERO, 'count': 0,
            }
        std_map[std_val]['billed'] += amt
        std_map[std_val]['paid'] += paid
        std_map[std_val]['pending'] += pend
        std_map[std_val]['receipted_paid'] += min(paid, alloc_paid)
        std_map[std_val]['legacy_paid'] += legacy_paid
        std_map[std_val]['count'] += 1

        if legacy_paid > MONEY_ZERO and ch.charge_date:
            ch_dt = timezone.localtime(ch.charge_date) if timezone.is_aware(ch.charge_date) else ch.charge_date
            mk = f"{ch_dt.year}-{ch_dt.month:02d}"
            monthly_legacy_map[mk] = monthly_legacy_map.get(mk, MONEY_ZERO) + legacy_paid

        # Apply item-level filters for itemized table display/export
        if cat_filter_norm and cat_filter_norm != 'ALL' and c_id != cat_filter_norm:
            continue
        if st_filter_norm == 'PENDING' and pend <= MONEY_ZERO:
            continue
        if st_filter_norm == 'PAID' and pend > MONEY_ZERO:
            continue

        sess_name = (
            ch.admission.session.name if ch.admission and ch.admission.session
            else (ch.session.name if ch.session else 'General')
        )
        receipt_nums = []
        seen_r = set()
        for a in active_allocs:
            if a.payment and a.payment.receipt_number and a.payment.receipt_number not in seen_r:
                seen_r.add(a.payment.receipt_number)
                receipt_nums.append(a.payment.receipt_number)

        local_ch_dt = timezone.localtime(ch.charge_date) if (ch.charge_date and timezone.is_aware(ch.charge_date)) else ch.charge_date
        serialized_items.append({
            'id': ch.id,
            'student_id': ch.student_id,
            'student_name': ch.student.full_name if ch.student else '—',
            'student_code': ch.student.student_code if ch.student else '—',
            'roll_number': ch.admission.roll_number if ch.admission and ch.admission.roll_number else '—',
            'standard': std_val,
            'branch_name': ch.branch.name if ch.branch else '—',
            'session_name': sess_name,
            'admission_id': ch.admission_id or '',
            'category_id': c_id,
            'category_name': c_name,
            'title': (ch.title or '').strip(),
            'label': _format_extra_charge_label(ch),
            'amount': amt,
            'paid_amount': paid,
            'balance_remaining': pend,
            'status': ch.status,
            'charge_date': local_ch_dt,
            'charge_date_display': local_ch_dt.strftime('%d %b %Y') if local_ch_dt else '—',
            'receipt_numbers': ', '.join(receipt_nums),
            'created_by': ch.created_by.name if ch.created_by else 'Staff',
        })

    category_breakdown = []
    for c_info in cat_map.values():
        b_amt = c_info['billedAmount']
        p_amt = c_info['paidAmount']
        rate = round((float(p_amt) / float(b_amt) * 100), 1) if b_amt > MONEY_ZERO else 0.0
        category_breakdown.append({
            'categoryId': c_info['categoryId'],
            'categoryName': c_info['categoryName'],
            'itemCount': c_info['itemCount'],
            'studentCount': len(c_info['studentIds']),
            'billedAmount': b_amt,
            'paidAmount': p_amt,
            'pendingAmount': c_info['pendingAmount'],
            'recoveryRate': rate,
        })
    category_breakdown.sort(key=lambda x: (x['billedAmount'], x['itemCount']), reverse=True)

    recovery_rate = round((float(total_paid) / float(total_billed) * 100), 1) if total_billed > MONEY_ZERO else 0.0
    filtered_billed = sum((x['amount'] for x in serialized_items), MONEY_ZERO)
    filtered_paid = sum((x['paid_amount'] for x in serialized_items), MONEY_ZERO)
    filtered_pending = sum((x['balance_remaining'] for x in serialized_items), MONEY_ZERO)

    return {
        'summary': {
            'totalBilled': total_billed,
            'totalPaid': total_paid,
            'totalPending': total_pending,
            'receiptedPaid': total_receipted_paid,
            'legacyPaid': total_legacy_paid,
            'recoveryRate': recovery_rate,
            'totalItems': len(all_charges),
            'totalStudents': len(all_student_ids),
            'pendingStudents': len(pending_student_ids),
            'categoryCount': len(category_breakdown),
            'filteredCount': len(serialized_items),
            'filteredBilled': filtered_billed,
            'filteredPaid': filtered_paid,
            'filteredPending': filtered_pending,
        },
        'categoryBreakdown': category_breakdown,
        'branchMap': branch_map,
        'standardMap': std_map,
        'monthlyLegacyMap': monthly_legacy_map,
        'items': serialized_items,
    }


def _build_student_profile_financials(student, current_adm=None, admissions_list=None, scope_s_id='ALL'):
    """
    Single source of truth for student profile financials integrating tuition FeePlans,
    PreviousSessionDue balances, and StudentExtraCharge add-ons.
    Mutates enrichment attributes onto each admission in admissions_list and returns
    a structured dictionary with fee_summary, previous_dues, all_previous_dues,
    unassigned_extra_charges, and current_extra_charges.
    """
    if admissions_list is None:
        admissions_list = list(
            student.admissions.select_related('branch', 'session', 'fee_plan')
            .prefetch_related('payments', 'fee_plan__installments', 'fee_plan__installments__allocations__payment')
            .order_by('-created_at')
        )

    by_adm, unassigned_charges, all_charges = _partition_student_extra_charges(student, admissions_list)

    for idx, adm in enumerate(admissions_list):
        fp = getattr(adm, 'fee_plan', None)
        adm_tuition_payable = fp.net_payable if fp and fp.net_payable else MONEY_ZERO
        adm_payments = [p for p in adm.payments.all() if not p.is_reversed]
        adm_tuition_paid = sum((p.tuition_amount for p in adm_payments), MONEY_ZERO)
        adm_tuition_pending = max(MONEY_ZERO, adm_tuition_payable - adm_tuition_paid)

        ex_charges = by_adm.get(adm.id, [])
        ex_tot, ex_paid, ex_pend = _sum_extra_charges(ex_charges)

        adm.adm_tuition_payable = adm_tuition_payable
        adm.adm_tuition_paid = adm_tuition_paid
        adm.adm_tuition_pending = adm_tuition_pending
        adm.adm_extra_total = ex_tot
        adm.adm_extra_paid = ex_paid
        adm.adm_extra_pending = ex_pend
        adm.adm_extra_charges = ex_charges

        adm.adm_payable = adm_tuition_payable + ex_tot
        adm.adm_total = adm.adm_payable
        adm.adm_paid = adm_tuition_paid + ex_paid
        adm.adm_pending = adm_tuition_pending + ex_pend
        adm.adm_is_cleared = (adm.adm_pending <= MONEY_ZERO and adm.adm_payable > MONEY_ZERO)
        adm.is_selected = bool(current_adm and adm.id == current_adm.id)
        adm.is_latest = (idx == 0)

    unassigned_tot, unassigned_paid, unassigned_pend = _sum_extra_charges(unassigned_charges)
    all_ex_tot, all_ex_paid, all_ex_pend = _sum_extra_charges(all_charges)

    current_adm_enriched = (
        next((a for a in admissions_list if current_adm and a.id == current_adm.id), None)
        if current_adm else None
    )
    if current_adm and current_adm_enriched:
        for attr in (
            'adm_tuition_payable', 'adm_tuition_paid', 'adm_tuition_pending',
            'adm_extra_total', 'adm_extra_paid', 'adm_extra_pending', 'adm_extra_charges',
            'adm_payable', 'adm_total', 'adm_paid', 'adm_pending', 'adm_is_cleared',
            'is_selected', 'is_latest',
        ):
            setattr(current_adm, attr, getattr(current_adm_enriched, attr))

    adm_source = current_adm_enriched or current_adm
    fee_plan = getattr(adm_source, 'fee_plan', None) if adm_source else None
    if current_adm_enriched:
        total_fees = fee_plan.total_fees if fee_plan else MONEY_ZERO
        total_discount = fee_plan.total_discount if fee_plan else MONEY_ZERO
        net_payable = fee_plan.net_payable if fee_plan else MONEY_ZERO
        tuition_paid = current_adm_enriched.adm_tuition_paid
        tuition_pending = current_adm_enriched.adm_tuition_pending
        session_extra_total = current_adm_enriched.adm_extra_total
        session_extra_paid = current_adm_enriched.adm_extra_paid
        session_extra_pending = current_adm_enriched.adm_extra_pending
        current_extra_charges = list(current_adm_enriched.adm_extra_charges)
    elif current_adm:
        total_fees = fee_plan.total_fees if fee_plan else MONEY_ZERO
        total_discount = fee_plan.total_discount if fee_plan else MONEY_ZERO
        net_payable = fee_plan.net_payable if fee_plan else MONEY_ZERO
        tuition_paid = sum((p.tuition_amount for p in current_adm.payments.all() if not p.is_reversed), MONEY_ZERO)
        tuition_pending = max(MONEY_ZERO, net_payable - tuition_paid)
        ex_charges = by_adm.get(current_adm.id, [])
        session_extra_total, session_extra_paid, session_extra_pending = _sum_extra_charges(ex_charges)
        current_extra_charges = list(ex_charges)
    else:
        total_fees = MONEY_ZERO
        total_discount = MONEY_ZERO
        net_payable = MONEY_ZERO
        tuition_paid = MONEY_ZERO
        tuition_pending = MONEY_ZERO
        session_extra_total = unassigned_tot
        session_extra_paid = unassigned_paid
        session_extra_pending = unassigned_pend
        current_extra_charges = list(unassigned_charges)

    net_session_fees = net_payable + session_extra_total
    total_paid = tuition_paid + session_extra_paid
    session_pending = tuition_pending + session_extra_pending

    all_previous_dues = list(student.previous_dues.select_related('original_session', 'current_session'))
    all_prev_total = sum((d.outstanding_amount for d in all_previous_dues), MONEY_ZERO)
    all_prev_collected = sum((d.collected_amount for d in all_previous_dues), MONEY_ZERO)
    all_previous_dues_pending = sum(
        (max(MONEY_ZERO, d.outstanding_amount - d.collected_amount) for d in all_previous_dues),
        MONEY_ZERO,
    )

    lifetime_total_fees = sum((adm.adm_payable for adm in admissions_list), MONEY_ZERO) + unassigned_tot + all_prev_total
    lifetime_paid_fees = sum((adm.adm_paid for adm in admissions_list), MONEY_ZERO) + unassigned_paid + all_prev_collected
    lifetime_pending_fees = sum((adm.adm_pending for adm in admissions_list), MONEY_ZERO) + unassigned_pend + all_previous_dues_pending
    overall_pending = lifetime_pending_fees

    previous_due_session_id = current_adm.session_id if current_adm else scope_s_id
    if previous_due_session_id and previous_due_session_id != 'ALL':
        previous_dues = [d for d in all_previous_dues if d.current_session_id == previous_due_session_id]
    else:
        previous_dues = list(all_previous_dues)
    previous_dues_pending = sum(
        (max(MONEY_ZERO, d.outstanding_amount - d.collected_amount) for d in previous_dues),
        MONEY_ZERO,
    )

    other_sessions_pending = max(MONEY_ZERO, overall_pending - session_pending)

    paid_percentage = (
        round(min(100.0, float(total_paid) / float(net_session_fees) * 100), 1)
        if net_session_fees and float(net_session_fees) > 0
        else (100.0 if total_paid and float(total_paid) > 0 else 0.0)
    )
    pending_percentage = round(max(0.0, 100.0 - float(paid_percentage)), 1)

    overall_paid_percentage = (
        round(min(100.0, float(lifetime_paid_fees) / float(lifetime_total_fees) * 100), 1)
        if lifetime_total_fees and float(lifetime_total_fees) > 0
        else (100.0 if lifetime_paid_fees and float(lifetime_paid_fees) > 0 else 0.0)
    )
    overall_pending_percentage = round(max(0.0, 100.0 - float(overall_paid_percentage)), 1)

    fee_summary = {
        'total_fees': total_fees,
        'total_discount': total_discount,
        'net_payable': net_payable,
        'net_session_fees': net_session_fees,
        'tuition_paid': tuition_paid,
        'tuition_pending': tuition_pending,
        'session_extra_total': session_extra_total,
        'session_extra_paid': session_extra_paid,
        'session_extra_pending': session_extra_pending,
        'unassigned_extra_total': unassigned_tot,
        'unassigned_extra_paid': unassigned_paid,
        'unassigned_extra_pending': unassigned_pend,
        'all_extra_total': all_ex_tot,
        'all_extra_paid': all_ex_paid,
        'all_extra_pending': all_ex_pend,
        'total_paid': total_paid,
        'paid_fees': total_paid,
        'session_pending': session_pending,
        'pending_fees': session_pending,
        'other_sessions_pending': other_sessions_pending,
        'previous_dues_pending': previous_dues_pending,
        'all_previous_dues_pending': all_previous_dues_pending,
        'overall_pending': overall_pending,
        'lifetime_total_fees': lifetime_total_fees,
        'lifetime_paid_fees': lifetime_paid_fees,
        'lifetime_pending_fees': lifetime_pending_fees,
        'paid_percentage': paid_percentage,
        'pending_percentage': pending_percentage,
        'overall_paid_percentage': overall_paid_percentage,
        'overall_pending_percentage': overall_pending_percentage,
    }
    return {
        'fee_summary': fee_summary,
        'previous_dues': previous_dues,
        'all_previous_dues': all_previous_dues,
        'current_extra_charges': current_extra_charges,
        'unassigned_extra_charges': unassigned_charges,
        'all_extra_charges': all_charges,
    }


def _record_admission_and_extra_payment(
    *,
    student,
    target_adm,
    amount,
    payment_mode,
    parsed_payment_date,
    reference_number,
    notes,
    next_due_datetime,
    current_user,
    payment_scope='COMBINED',
    extra_charge_id=None,
    allow_duplicate=True,
):
    """
    Atomically record an official fee payment receipt covering Tuition Installments,
    Extra Charges & Add-ons, or a Combined settlement for a student admission.
    Returns (payment, remaining_session_after).
    """
    scope = str(payment_scope or 'COMBINED').strip().upper()
    if scope not in ('COMBINED', 'TUITION', 'EXTRA_CHARGE'):
        scope = 'COMBINED'
    extra_charge_id = str(extra_charge_id or '').strip() or None

    with transaction.atomic():
        if target_adm:
            target_adm = StudentAdmission.objects.select_for_update().get(id=target_adm.id)
            fee_plan = FeePlan.objects.select_for_update().filter(admission=target_adm).first()
            net_payable = (fee_plan.net_payable if fee_plan else MONEY_ZERO).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            already_tuition_paid = sum((p.tuition_amount for p in target_adm.payments.filter(is_reversed=False)), MONEY_ZERO)
            tuition_pending = max(MONEY_ZERO, (net_payable - already_tuition_paid).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP))
        else:
            fee_plan = None
            net_payable = MONEY_ZERO
            tuition_pending = MONEY_ZERO

        if not allow_duplicate:
            five_mins_ago = timezone.now() - timedelta(minutes=5)
            dup = Payment.objects.filter(
                student=student,
                total_amount=amount,
                payment_mode=payment_mode,
                created_at__gte=five_mins_ago,
                is_reversed=False,
            ).first()
            if dup:
                raise _ValidationAbort(('DUP', dup.receipt_number))

        admissions_all = list(student.admissions.all())
        by_adm_map, unassigned_charges, _ = _partition_student_extra_charges(student, admissions_all)
        adm_charges = by_adm_map.get(target_adm.id, []) if target_adm else []
        is_restricted_mgr = bool(
            current_user and current_user.is_branch_manager
            and has_permission(current_user, 'restricted_to_assigned_branch')
        )
        scoped_unassigned = [
            c for c in unassigned_charges
            if not is_restricted_mgr or is_user_authorized_for_branch(current_user, c.branch_id)
        ]
        eligible_charges = list(adm_charges) + scoped_unassigned

        if scope == 'EXTRA_CHARGE' and extra_charge_id:
            locked_ch = StudentExtraCharge.objects.select_for_update().select_related(
                'category', 'admission', 'session', 'branch'
            ).filter(id=extra_charge_id, student=student).first()
            if not locked_ch:
                raise _ValidationAbort("Selected extra charge record was not found for this student.")
            if not is_user_authorized_for_branch(current_user, locked_ch.branch_id):
                raise _ValidationAbort("Access Denied: You cannot collect extra charges outside your assigned branch.")
            if target_adm and locked_ch.admission_id and locked_ch.admission_id != target_adm.id:
                raise _ValidationAbort("Selected extra charge belongs to a different enrollment session/branch.")
            extra_targets = [locked_ch]
        elif scope in ('COMBINED', 'EXTRA_CHARGE'):
            eligible_ids = [c.id for c in eligible_charges if c.balance_remaining > MONEY_ZERO]
            if eligible_ids:
                extra_targets = list(
                    StudentExtraCharge.objects.select_for_update().select_related(
                        'category', 'admission', 'session', 'branch'
                    ).filter(id__in=eligible_ids).order_by('charge_date', 'created_at')
                )
            else:
                extra_targets = []
        else:
            extra_targets = []

        extra_pending_scope = sum((ch.balance_remaining for ch in extra_targets), MONEY_ZERO).quantize(
            MONEY_QUANTUM, rounding=ROUND_HALF_UP
        )
        all_session_extra_pending = sum(
            (ch.balance_remaining for ch in adm_charges), MONEY_ZERO
        ).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)

        if scope == 'TUITION':
            max_payable = tuition_pending
            scope_label = f"tuition due for {target_adm.session.name}" if target_adm and target_adm.session else "tuition due"
        elif scope == 'EXTRA_CHARGE':
            max_payable = extra_pending_scope
            if extra_charge_id and extra_targets:
                scope_label = f"extra charge '{_format_extra_charge_label(extra_targets[0])}'"
            else:
                scope_label = "pending extra charges"
        else:
            max_payable = (tuition_pending + extra_pending_scope).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            scope_label = f"session balance due for {target_adm.session.name}" if target_adm and target_adm.session else "session balance due"

        if max_payable <= MONEY_ZERO:
            raise _ValidationAbort(f"There is no remaining balance on {scope_label}.")
        if amount > max_payable:
            raise _ValidationAbort(
                f"Payment amount (₹{amount:,.0f}) exceeds remaining {scope_label} (₹{max_payable:,.0f}). Overpayment is prevented."
            )

        if scope == 'TUITION':
            tuition_to_allocate = amount
            extra_to_allocate = MONEY_ZERO
        elif scope == 'EXTRA_CHARGE':
            tuition_to_allocate = MONEY_ZERO
            extra_to_allocate = amount
        else:
            tuition_to_allocate = min(amount, tuition_pending).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            extra_to_allocate = (amount - tuition_to_allocate).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)

        if scope == 'EXTRA_CHARGE' and extra_charge_id and extra_targets:
            ch0 = extra_targets[0]
            pay_adm = ch0.admission or target_adm
            pay_branch = ch0.branch or (pay_adm.branch if pay_adm else Branch.objects.filter(is_active=True).first())
            pay_session = ch0.session or (pay_adm.session if pay_adm else AcademicSession.objects.filter(is_current=True, isActive=True).first())
        else:
            pay_adm = target_adm
            pay_branch = target_adm.branch if target_adm else Branch.objects.filter(is_active=True).first()
            pay_session = target_adm.session if target_adm else AcademicSession.objects.filter(is_current=True, isActive=True).first()

        if tuition_to_allocate > MONEY_ZERO and fee_plan:
            if fee_plan.installments.count() == 0:
                Installment.objects.create(
                    fee_plan=fee_plan,
                    installment_no=1,
                    label='Session Fee',
                    due_date=timezone.now(),
                    amount_due=net_payable,
                )
            installment_capacity = sum(
                max(
                    MONEY_ZERO,
                    inst.amount_due - sum(
                        (a.allocated_amount for a in inst.allocations.filter(payment__is_reversed=False)),
                        MONEY_ZERO,
                    ),
                )
                for inst in fee_plan.installments.select_for_update().all()
            )
            if tuition_to_allocate > installment_capacity:
                last_inst = fee_plan.installments.order_by('installment_no').last()
                if last_inst:
                    last_inst.amount_due += (tuition_to_allocate - installment_capacity)
                    last_inst.save(update_fields=['amount_due'])

        receipt_no = generate_sequential_receipt_number(pay_branch, pay_session)
        payment = Payment.objects.create(
            student=student,
            branch=pay_branch,
            session=pay_session,
            admission=pay_adm,
            receipt_number=receipt_no,
            total_amount=amount,
            extra_charge_amount=extra_to_allocate,
            payment_mode=payment_mode,
            payment_date=parsed_payment_date,
            reference_number=reference_number,
            notes=notes,
            received_by=current_user,
            created_by=current_user,
        )

        # Allocate tuition portion across installments using FIFO
        if tuition_to_allocate > MONEY_ZERO and fee_plan:
            remaining_tuition = tuition_to_allocate
            for inst in fee_plan.installments.select_for_update().all().order_by('installment_no'):
                if remaining_tuition <= MONEY_ZERO:
                    break
                inst_paid = sum((a.allocated_amount for a in inst.allocations.filter(payment__is_reversed=False)), MONEY_ZERO)
                needed = max(MONEY_ZERO, inst.amount_due - inst_paid)
                if needed > MONEY_ZERO:
                    alloc_now = min(remaining_tuition, needed)
                    PaymentAllocation.objects.create(
                        payment=payment,
                        installment=inst,
                        allocated_amount=alloc_now,
                    )
                    remaining_tuition -= alloc_now

            if remaining_tuition > MONEY_ZERO:
                last_inst = fee_plan.installments.order_by('installment_no').last()
                if last_inst:
                    last_inst.amount_due += remaining_tuition
                    last_inst.save(update_fields=['amount_due'])
                    PaymentAllocation.objects.create(
                        payment=payment,
                        installment=last_inst,
                        allocated_amount=remaining_tuition,
                    )

            if next_due_datetime and (tuition_pending - tuition_to_allocate) > MONEY_ZERO:
                for inst in fee_plan.installments.all().order_by('installment_no'):
                    inst_paid = sum((a.allocated_amount for a in inst.allocations.filter(payment__is_reversed=False)), MONEY_ZERO)
                    if inst.amount_due > inst_paid:
                        inst.due_date = next_due_datetime
                        inst.save()
                        break

        # Allocate extra charge portion across targeted extra charges (FIFO)
        extra_in_session_allocated = MONEY_ZERO
        if extra_to_allocate > MONEY_ZERO:
            adm_charge_ids = {c.id for c in adm_charges}
            rem_extra = extra_to_allocate
            for ch in extra_targets:
                if rem_extra <= MONEY_ZERO:
                    break
                needed = ch.balance_remaining
                if needed > MONEY_ZERO:
                    alloc_now = min(rem_extra, needed)
                    ExtraChargePaymentAllocation.objects.create(
                        payment=payment,
                        extra_charge=ch,
                        charge_label=_format_extra_charge_label(ch),
                        allocated_amount=alloc_now,
                    )
                    ch.paid_amount = (ch.paid_amount or MONEY_ZERO) + alloc_now
                    ch.payment_mode = payment_mode
                    ch.sync_status()
                    ch.save()
                    if ch.id in adm_charge_ids:
                        extra_in_session_allocated += alloc_now
                    rem_extra -= alloc_now

        tuition_rem_after = max(MONEY_ZERO, tuition_pending - tuition_to_allocate)
        extra_rem_after = max(MONEY_ZERO, all_session_extra_pending - extra_in_session_allocated)
        remaining_session_after = (tuition_rem_after + extra_rem_after).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)

    return payment, remaining_session_after


def _reverse_payment_atomically(payment_id, current_user, refund_mode, reversal_reason, student_id=None):
    """
    Atomically reverse/refund a Payment receipt and roll back PreviousSessionDue
    and StudentExtraCharge paid balances linked via ExtraChargePaymentAllocation.
    """
    refund_mode = str(refund_mode or 'CASH').strip().upper()
    if refund_mode not in VALID_PAYMENT_MODES:
        refund_mode = 'CASH'
    formatted_reason = f"[REFUND via {refund_mode}] {reversal_reason or 'Fee refund requested'}"

    with transaction.atomic():
        lookup = {'id': payment_id}
        if student_id:
            lookup['student_id'] = student_id
        locked_payment = Payment.objects.select_for_update().get(**lookup)
        if locked_payment.is_reversed:
            raise _ValidationAbort(f"Receipt #{locked_payment.receipt_number} has already been refunded/reversed.")

        locked_payment.is_reversed = True
        locked_payment.reversal_reason = formatted_reason
        locked_payment.reversed_at = timezone.now()
        locked_payment.reversed_by = current_user
        locked_payment.updated_by = current_user
        locked_payment.save()

        if locked_payment.previous_due_id:
            pd = PreviousSessionDue.objects.select_for_update().get(id=locked_payment.previous_due_id)
            pd.collected_amount = max(MONEY_ZERO, pd.collected_amount - locked_payment.total_amount)
            pd.save()

        for ex_alloc in locked_payment.extra_charge_allocations.select_related('extra_charge').all():
            if ex_alloc.extra_charge_id:
                locked_ch = StudentExtraCharge.objects.select_for_update().filter(id=ex_alloc.extra_charge_id).first()
                if locked_ch:
                    locked_ch.paid_amount = max(
                        MONEY_ZERO,
                        (locked_ch.paid_amount or MONEY_ZERO) - (ex_alloc.allocated_amount or MONEY_ZERO),
                    )
                    locked_ch.sync_status()
                    locked_ch.save()

    invalidate_financial_cache()
    invalidate_student_cache(locked_payment.student_id)
    return locked_payment


def get_payment_point_in_time_balance(payment, admission_payments=None):
    """
    Computes the remaining due balance for an admission (tuition + extra charges) or
    previous due as of the point in time this payment receipt was recorded.
    Ensures historical reprints accurately reflect the ledger balance at the time of issue,
    rather than being distorted by subsequent payments or charges.
    """
    def _is_prior_payment(x):
        return (
            x.payment_date < payment.payment_date
            or (x.payment_date == payment.payment_date and x.created_at < payment.created_at)
            or (x.payment_date == payment.payment_date and x.created_at == payment.created_at and str(x.id) < str(payment.id))
        )

    def _compute_extra_charges_rem(charges_qs):
        extra_rem = MONEY_ZERO
        allocated_ids = set(
            payment.extra_charge_allocations.exclude(extra_charge_id__isnull=True).values_list('extra_charge_id', flat=True)
        )
        for ch in charges_qs:
            if not (ch.id in allocated_ids or (ch.created_at and payment.created_at and ch.created_at <= payment.created_at)):
                continue
            ch_amt = ch.amount or MONEY_ZERO
            all_allocs = list(ch.payment_allocations.select_related('payment').filter(payment__is_reversed=False))
            total_receipted_paid = sum((a.allocated_amount or MONEY_ZERO for a in all_allocs), MONEY_ZERO)
            unreceipted_baseline = max(MONEY_ZERO, (ch.paid_amount or MONEY_ZERO) - total_receipted_paid)
            paid_via_receipts_as_of = sum(
                (
                    a.allocated_amount or MONEY_ZERO
                    for a in all_allocs
                    if (a.payment_id == payment.id and not payment.is_reversed) or _is_prior_payment(a.payment)
                ),
                MONEY_ZERO,
            )
            ch_paid_as_of = min(ch_amt, unreceipted_baseline + paid_via_receipts_as_of)
            extra_rem += max(MONEY_ZERO, ch_amt - ch_paid_as_of)
        return extra_rem

    remaining_balance = MONEY_ZERO
    if payment.previous_due:
        pd = payment.previous_due
        prior_filter = (
            Q(payment_date__lt=payment.payment_date)
            | Q(payment_date=payment.payment_date, created_at__lt=payment.created_at)
            | Q(payment_date=payment.payment_date, created_at=payment.created_at, id__lt=payment.id)
        )
        prior_paid = pd.payments.filter(
            is_reversed=False
        ).filter(prior_filter).aggregate(tot=Sum('total_amount'))['tot'] or MONEY_ZERO

        cumulative_paid = prior_paid + (payment.total_amount if not payment.is_reversed else MONEY_ZERO)
        remaining_balance = max(MONEY_ZERO, pd.outstanding_amount - cumulative_paid)

    elif payment.admission:
        tot = payment.admission.fee_plan.net_payable if hasattr(payment.admission, 'fee_plan') and payment.admission.fee_plan else MONEY_ZERO
        if admission_payments is not None:
            prior_payments = [
                x for x in admission_payments
                if not x.is_reversed and x.id != payment.id and _is_prior_payment(x)
            ]
            prior_paid = sum((x.tuition_amount for x in prior_payments), MONEY_ZERO)
        else:
            prior_filter = (
                Q(payment_date__lt=payment.payment_date)
                | Q(payment_date=payment.payment_date, created_at__lt=payment.created_at)
                | Q(payment_date=payment.payment_date, created_at=payment.created_at, id__lt=payment.id)
            )
            prior_paid = payment.admission.payments.filter(
                is_reversed=False
            ).filter(prior_filter).aggregate(
                tot=Coalesce(
                    Sum(F('total_amount') - F('extra_charge_amount')),
                    Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)),
                )
            )['tot'] or MONEY_ZERO

        curr_tuition = payment.tuition_amount if not payment.is_reversed else MONEY_ZERO
        tuition_remaining = max(MONEY_ZERO, tot - (prior_paid + curr_tuition))

        allocated_ids = list(
            payment.extra_charge_allocations.exclude(extra_charge_id__isnull=True).values_list('extra_charge_id', flat=True)
        )
        adm_extra_qs = StudentExtraCharge.objects.filter(student=payment.student).filter(
            Q(admission=payment.admission)
            | Q(admission__isnull=True, session=payment.admission.session)
            | Q(id__in=allocated_ids)
        ).prefetch_related('payment_allocations__payment')
        extra_remaining = _compute_extra_charges_rem(adm_extra_qs)
        remaining_balance = tuition_remaining + extra_remaining

    elif payment.extra_charge_allocations.exists():
        allocated_ids = list(
            payment.extra_charge_allocations.exclude(extra_charge_id__isnull=True).values_list('extra_charge_id', flat=True)
        )
        unlinked_qs = StudentExtraCharge.objects.filter(student=payment.student).filter(
            Q(id__in=allocated_ids) | Q(admission__isnull=True)
        ).prefetch_related('payment_allocations__payment')
        remaining_balance = _compute_extra_charges_rem(unlinked_qs)

    return remaining_balance


def get_student_multi_session_dues_breakdown(
    student,
    *,
    exclude_admission_id=None,
    exclude_previous_due_id=None,
    current_balance=MONEY_ZERO,
    include_unassigned_extra=True,
):
    """
    Compute pending fees across all other active admissions, StudentExtraCharge add-ons,
    and carried-forward PreviousSessionDue records for a student so WhatsApp receipts and
    reminders clearly show both current-session dues and other-session / overall dues.
    Returns (other_sessions_dues, other_sessions_total, overall_pending).
    """
    if not student:
        try:
            curr = Decimal(str(current_balance or 0))
        except Exception:
            curr = MONEY_ZERO
        return [], MONEY_ZERO, max(MONEY_ZERO, curr)

    other_dues = []
    other_total = MONEY_ZERO

    admissions_iter = list(student.admissions.all())
    by_adm, unassigned_extra, _ = _partition_student_extra_charges(student, admissions_iter)

    for adm in admissions_iter:
        if not adm.is_active:
            continue
        if exclude_admission_id and str(adm.id) == str(exclude_admission_id):
            continue
        fp = getattr(adm, 'fee_plan', None)
        net_f = fp.net_payable if fp else MONEY_ZERO
        paid_f = sum((p.tuition_amount for p in adm.payments.all() if not p.is_reversed), MONEY_ZERO)
        tuition_pend = max(MONEY_ZERO, net_f - paid_f)
        _, _, ex_pend = _sum_extra_charges(by_adm.get(adm.id, []))
        pend = tuition_pend + ex_pend
        if pend > MONEY_ZERO:
            sess_name = adm.session.name if adm.session else 'Other Session'
            other_dues.append({
                'session_name': sess_name,
                'standard': adm.standard or 'General',
                'pending': float(pend),
            })
            other_total += pend

    if include_unassigned_extra and unassigned_extra:
        _, _, un_pend = _sum_extra_charges(unassigned_extra)
        if un_pend > MONEY_ZERO:
            other_dues.append({
                'session_name': 'Extra Charges & Add-ons',
                'standard': '',
                'pending': float(un_pend),
            })
            other_total += un_pend

    for pd in student.previous_dues.all():
        if exclude_previous_due_id and str(pd.id) == str(exclude_previous_due_id):
            continue
        pd_pend = max(MONEY_ZERO, pd.outstanding_amount - pd.collected_amount)
        if pd_pend > MONEY_ZERO:
            orig_sess = pd.original_session.name if pd.original_session else 'Prior'
            other_dues.append({
                'session_name': f"Prior Dues ({orig_sess})",
                'standard': '',
                'pending': float(pd_pend),
            })
            other_total += pd_pend

    try:
        curr_dec = Decimal(str(current_balance or 0))
    except Exception:
        curr_dec = MONEY_ZERO
    overall = max(MONEY_ZERO, curr_dec) + other_total
    return other_dues, other_total, overall


def can_manage_system(request):
    """Return whether the authenticated account may change system data."""
    current_user = _resolve_current_user(request)
    return bool(current_user and current_user.role in SYSTEM_ADMIN_ROLES)



# -------------------------------------------------------------------
# Authentication Views (Login, Logout, Developer OTP)
# -------------------------------------------------------------------

def landing_view(request):
    """Public website introduction; allows both visitors and logged-in staff/admins to view the live site."""
    banner = WebsiteBanner.objects.filter(is_active=True).first()
    notifications = list(WebsiteNotification.objects.filter(is_active=True).prefetch_related('documents').order_by('-is_pinned', 'sort_order', '-created_at'))
    toppers = list(WebsiteTopper.objects.filter(is_active=True).order_by('sort_order', '-created_at'))
    page_meta = WebsitePageMeta.objects.filter(page_key='home').first()
    context = {
        'website_banner': banner,
        'website_notifications': notifications,
        'website_toppers': toppers,
        'page_meta': page_meta,
    }
    return render(request, 'landing.html', context)


def public_batches_view(request):
    """Public Showcase of Batches & Structured Academic Programs."""
    banner = WebsiteBanner.objects.filter(is_active=True).first()
    batches = list(WebsiteBatchCard.objects.filter(is_active=True).order_by('sort_order', 'id'))
    page_meta = WebsitePageMeta.objects.filter(page_key='batches').first()
    context = {
        'website_banner': banner,
        'website_batches': batches,
        'page_meta': page_meta,
    }
    return render(request, 'batches.html', context)


def _group_gallery_items_by_category(items, categories):
    """
    Group active gallery items by active WebsiteGalleryCategory, omitting empty categories.
    Any active items not linked to an active category fall back to 'Campus Life Highlights'.
    """
    sections = []
    assigned_ids = set()

    for cat in categories:
        cat_name_norm = (cat.name or '').strip().lower()
        cat_items = [
            item for item in items
            if item.id not in assigned_ids and (
                item.category_ref_id == cat.id
                or (
                    item.category_ref_id is None
                    and ((item.category or '').strip().lower() == cat_name_norm or item.category_slug == cat.slug)
                )
            )
        ]
        if not cat_items:
            continue
        for item in cat_items:
            assigned_ids.add(item.id)
            item.effective_category_slug = cat.slug

        sections.append({
            'id': cat.id,
            'name': cat.name,
            'slug': cat.slug,
            'items': cat_items,
            'count': len(cat_items),
        })

    unassigned = [item for item in items if item.id not in assigned_ids]
    if unassigned:
        for item in unassigned:
            item.effective_category_slug = 'campus-life-highlights'
        sections.append({
            'id': 'general',
            'name': 'Campus Life Highlights',
            'slug': 'campus-life-highlights',
            'items': unassigned,
            'count': len(unassigned),
        })

    return sections


def public_photo_gallery_view(request):
    """
    Public Showcase of Campus & Achievement Photos.
    Organized into dedicated sections per category that has uploaded photos,
    each with its own carousel, slide preview, and fullscreen lightbox.
    """
    banner = WebsiteBanner.objects.filter(is_active=True).first()
    all_photos = [
        p for p in WebsiteGalleryItem.objects.filter(
            is_active=True, media_type='IMAGE'
        ).select_related('category_ref').order_by('sort_order', '-created_at')
        if (p.file_url or '').strip()
    ]
    page_meta = WebsitePageMeta.objects.filter(page_key='gallery').first()
    categories = list(WebsiteGalleryCategory.objects.filter(is_active=True).order_by('sort_order', 'name'))

    grouped_sections = _group_gallery_items_by_category(all_photos, categories)
    sections = [
        {
            'id': s['id'],
            'name': s['name'],
            'slug': s['slug'],
            'photos': s['items'],
            'count': s['count'],
            'has_uploaded': True,
        }
        for s in grouped_sections
    ]

    flat_photos = [p for s in sections for p in s['photos']]

    context = {
        'website_banner': banner,
        'category_sections': sections,
        'all_photos_flat': flat_photos,
        'total_photos_count': len(flat_photos),
        'page_meta': page_meta,
    }
    return render(request, 'photo_gallery.html', context)


def public_video_gallery_view(request):
    """Public Showcase of Video Lectures & Topper Interviews."""
    banner = WebsiteBanner.objects.filter(is_active=True).first()
    videos = [
        v for v in WebsiteGalleryItem.objects.filter(
            is_active=True, media_type='VIDEO'
        ).select_related('category_ref').order_by('sort_order', '-created_at')
        if (v.file_url or '').strip()
    ]
    page_meta = WebsitePageMeta.objects.filter(page_key='gallery').first()
    categories = list(WebsiteGalleryCategory.objects.filter(is_active=True).order_by('sort_order', 'name'))

    for v in videos:
        yt_info = parse_youtube_url(v.file_url)
        if yt_info['is_youtube']:
            v.normalized_embed_url = yt_info['embed_url']
            if not v.thumbnail_url:
                v.thumbnail_url = yt_info['thumbnail_url']
        else:
            v.normalized_embed_url = v.file_url

    grouped_sections = _group_gallery_items_by_category(videos, categories)
    visible_categories = [
        {'id': s['id'], 'name': s['name'], 'slug': s['slug']}
        for s in grouped_sections
    ]

    context = {
        'website_banner': banner,
        'gallery_videos': videos,
        'gallery_categories': visible_categories,
        'page_meta': page_meta,
    }
    return render(request, 'video_gallery.html', context)


def public_about_us_view(request):
    """Public Showcase of Institutional Heritage, Director Vision & Faculty."""
    banner = WebsiteBanner.objects.filter(is_active=True).first()
    page_meta = WebsitePageMeta.objects.filter(page_key='about').first()
    context = {
        'website_banner': banner,
        'page_meta': page_meta,
    }
    return render(request, 'about_us.html', context)


def public_contact_us_view(request):
    """Public Contact Desk & Campus Directory for Vaijapur, Kopargaon & Yeola."""
    ensure_website_default_data()
    campuses = list(WebsiteCampus.objects.filter(is_active=True).order_by('sort_order', 'name'))
    banner = WebsiteBanner.objects.filter(is_active=True).first()
    page_meta = WebsitePageMeta.objects.filter(page_key='contact').first()
    context = {
        'website_campuses': campuses,
        'website_banner': banner,
        'page_meta': page_meta,
    }
    return render(request, 'contact_us.html', context)

def _render_login_page(request, license_status, next_url, active_tab='owner', **extra):
    context = {
        'license': license_status,
        'next_url': next_url,
        'active_tab': active_tab,
        'owner_captcha': generate_captcha_challenge('login_owner'),
        'dev_otp_captcha': generate_captcha_challenge('dev_otp'),
    }
    context.update(extra)
    return render(request, 'login.html', context)


def login_view(request):
    """
    User & Developer Authentication matching React LoginPage.tsx.
    Protected by server-side cryptographic CAPTCHA + honeypot anti-bot checks.
    """
    license_status = get_license_status()
    requested_tab = request.GET.get('tab', 'owner')

    # If already logged in, redirect to workspace or developer portal
    # Allow accessing ?tab=developer when license is expired/locked so support can sign in cleanly
    user_id = request.session.get('user_id')
    if user_id and request.method == 'GET':
        user = User.objects.filter(id=user_id, is_active=True).first()
        if user:
            if user.is_developer:
                return redirect('developer_portal')
            if license_status['isActive'] and not license_status['isExpired'] and requested_tab != 'developer':
                return redirect('dashboard')
        else:
            request.session.pop('user_id', None)

    requested_next = request.GET.get('next') or request.POST.get('next') or '/app/'
    next_url = requested_next if url_has_allowed_host_and_scheme(
        requested_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ) else '/app/'

    if request.method == 'POST':
        login_type = request.POST.get('login_type', 'owner')

        # 1. CLASS OWNER PASSWORD LOGIN
        if login_type == 'owner':
            username = request.POST.get('username', '').strip().lower()
            password = request.POST.get('password', '')
            captcha_token = request.POST.get('captcha_token', '')
            captcha_answer = request.POST.get('captcha_answer', '')
            honeypot_val = request.POST.get('website_hp', '')

            captcha_ok, captcha_err = verify_captcha_submission(
                captcha_token,
                captcha_answer,
                expected_scope='login_owner',
                honeypot_value=honeypot_val,
            )
            if not captcha_ok:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='owner',
                    error_msg=captcha_err,
                    entered_username=username,
                    captcha_error=True,
                )

            if not username or not password:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='owner',
                    error_msg='Please enter both username and password.',
                    entered_username=username,
                )

            user = User.objects.filter(username=username).first()
            if not user or not verify_password(password, user.password, user.salt):
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='owner',
                    error_msg='Invalid username or password.',
                    entered_username=username,
                )

            if not user.is_active:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='owner',
                    error_msg='Your user account has been disabled. Please contact the developer.',
                    entered_username=username,
                )

            # Developer is prohibited from password login
            if user.is_developer:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='owner',
                    error_msg='Developer password login is disabled. Please switch to the "Developer (OTP)" tab to authenticate with your verified email.',
                    entered_username=username,
                )

            # Check license block for class owner
            if not license_status['isActive'] or license_status['isExpired']:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='owner',
                    error_msg='Software subscription plan is expired or inactive. Call support team to renew your subscription.',
                    entered_username=username,
                )

            # Log user in (cycle session key to prevent session fixation)
            request.session.cycle_key()
            request.session['user_id'] = str(user.id)
            request.session['user_role'] = user.role
            request.session['user_name'] = user.name
            request.session['user_pw_fp'] = compute_session_user_fingerprint(user)
            if user.is_branch_manager and user.branch_id:
                request.session['selected_branch_id'] = str(user.branch_id)
            else:
                request.session.pop('selected_branch_id', None)
            messages.success(request, f"Welcome back, {user.name}!")
            return redirect(next_url)

        # 2. DEVELOPER OTP LOGIN
        elif login_type == 'developer':
            email = request.POST.get('email', '').strip().lower()
            otp_code = request.POST.get('otp_code', '').strip()

            if not email or not otp_code:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='developer',
                    error_msg='Please enter your developer email and the 6-digit verification code.',
                    entered_email=email,
                )

            success, msg = verify_developer_otp(email, otp_code)
            if not success:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='developer',
                    error_msg=msg,
                    entered_email=email,
                )

            # Developer verified, fetch active developer user or create cleanly with random unusable password
            dev_user = User.objects.filter(role='DEVELOPER').first()
            if dev_user and not dev_user.is_active:
                return _render_login_page(
                    request,
                    license_status,
                    next_url,
                    active_tab='developer',
                    error_msg='Developer account is inactive.',
                    entered_email=email,
                )
            if not dev_user:
                dev_hash, dev_salt = hash_password(secrets.token_urlsafe(32))
                dev_user, _ = User.objects.get_or_create(
                    username='developer',
                    defaults={
                        'name': 'Software Developer',
                        'password': dev_hash,
                        'salt': dev_salt,
                        'role': 'DEVELOPER',
                        'is_active': True,
                    },
                )

            request.session.cycle_key()
            request.session['user_id'] = str(dev_user.id)
            request.session['user_role'] = dev_user.role
            request.session['user_name'] = dev_user.name
            request.session['user_pw_fp'] = compute_session_user_fingerprint(dev_user)
            messages.success(request, "Developer authentication successful. Access granted.")
            explicit_next = request.POST.get('next', '').strip() or request.GET.get('next', '').strip()
            if (
                explicit_next
                and explicit_next not in ('/login/', '/app/')
                and url_has_allowed_host_and_scheme(
                    explicit_next,
                    allowed_hosts={request.get_host()},
                    require_https=request.is_secure(),
                )
            ):
                return redirect(explicit_next)
            return redirect('developer_portal')

    return _render_login_page(
        request,
        license_status,
        next_url,
        active_tab=requested_tab,
    )


@require_POST
def logout_view(request):
    """
    Clears session and logs user out safely via CSRF-protected POST.
    """
    request.session.flush()
    messages.info(request, "You have been safely signed out.")
    return redirect('login')


@require_GET
@ensure_csrf_cookie
def api_captcha_challenge_view(request):
    """
    Stateless CAPTCHA challenge generator for open forms (public inquiries,
    owner login, developer OTP). Rate-limited per IP and sets no-store headers.
    """
    if not _client_ip_rate_limit(request, 'captcha_gen', limit=60, window_seconds=60):
        return JsonResponse({
            'success': False,
            'error': 'Too many security check refreshes. Please wait a moment and try again.',
        }, status=429)

    scope = (request.GET.get('scope') or 'public_inquiry').strip()
    if scope not in VALID_CAPTCHA_SCOPES:
        return JsonResponse({'success': False, 'error': 'Invalid CAPTCHA scope.'}, status=400)

    challenge = generate_captcha_challenge(scope)
    resp = JsonResponse({'success': True, 'captcha': challenge})
    resp['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp['Pragma'] = 'no-cache'
    return resp


@require_POST
def api_developer_send_otp_view(request):
    """
    Dispatches single-use OTP code to authorized developer email.
    Protected by visual CAPTCHA + honeypot and per-IP burst throttling to prevent SMTP flooding.
    """
    try:
        body = json.loads(request.body.decode('utf-8'))
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = request.POST

    email = str(body.get('email', '') or '').strip()
    captcha_token = str(body.get('captcha_token', '') or '').strip()
    captcha_answer = str(body.get('captcha_answer', '') or '').strip()
    honeypot_val = str(body.get('website_hp', '') or '').strip()

    if not email:
        return JsonResponse({'success': False, 'error': 'Developer email is required.'}, status=400)

    captcha_ok, captcha_err = verify_captcha_submission(
        captcha_token,
        captcha_answer,
        expected_scope='dev_otp',
        honeypot_value=honeypot_val,
    )
    if not captcha_ok:
        return JsonResponse({
            'success': False,
            'error': captcha_err,
            'captcha_error': True,
            'captcha': generate_captcha_challenge('dev_otp'),
        }, status=400)

    client_ip = (request.META.get('HTTP_X_FORWARDED_FOR') or request.META.get('REMOTE_ADDR') or 'unknown').split(',')[0].strip()
    rate_key = f"dev_otp_send_rl_{hashlib.sha256(client_ip.encode('utf-8')).hexdigest()[:16]}"
    send_count = safe_cache_get(rate_key, 0) or 0
    if int(send_count) >= 15:
        return JsonResponse({
            'success': False,
            'error': 'Too many OTP requests. Please wait a minute and try again.',
            'captcha': generate_captcha_challenge('dev_otp'),
        }, status=429)
    safe_cache_set(rate_key, int(send_count) + 1, 60)

    success, code, msg = generate_and_send_developer_otp(email)
    fresh_captcha = generate_captcha_challenge('dev_otp')
    if success:
        return JsonResponse({'success': True, 'message': msg, 'captcha': fresh_captcha})
    return JsonResponse({'success': False, 'error': msg, 'captcha': fresh_captcha})


@require_POST
def api_developer_verify_otp_view(request):
    """
    Asynchronously verifies developer OTP and authenticates developer session.
    """
    try:
        body = json.loads(request.body.decode('utf-8'))
        email = body.get('email', '').strip().lower()
        otp_code = str(body.get('otp_code', '')).strip()
        next_url = body.get('next', '').strip()
    except Exception:
        email = request.POST.get('email', '').strip().lower()
        otp_code = str(request.POST.get('otp_code', '')).strip()
        next_url = request.POST.get('next', '').strip()

    if not email or not otp_code:
        return JsonResponse({'success': False, 'error': 'Please enter both developer email and 6-digit verification code.'})

    success, msg = verify_developer_otp(email, otp_code)
    if not success:
        return JsonResponse({'success': False, 'error': msg})

    # Ensure active developer user exists
    dev_user = User.objects.filter(role='DEVELOPER').first()
    if dev_user and not dev_user.is_active:
        return JsonResponse({'success': False, 'error': 'Developer account is inactive.'}, status=403)
    if not dev_user:
        dev_hash, dev_salt = hash_password(secrets.token_urlsafe(32))
        dev_user, _ = User.objects.get_or_create(
            username='developer',
            defaults={
                'name': 'Software Developer',
                'password': dev_hash,
                'salt': dev_salt,
                'role': 'DEVELOPER',
                'is_active': True,
            },
        )

    request.session.cycle_key()
    request.session['user_id'] = str(dev_user.id)
    request.session['user_role'] = dev_user.role
    request.session['user_name'] = dev_user.name
    request.session['user_pw_fp'] = compute_session_user_fingerprint(dev_user)
    messages.success(request, "Developer authentication successful. Access granted.")

    if (
        next_url
        and next_url != '/login/'
        and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
    ):
        redirect_url = next_url
    else:
        redirect_url = '/developer-portal/'
    return JsonResponse({
        'success': True,
        'message': 'Developer authentication successful.',
        'redirect_url': redirect_url
    })


# -------------------------------------------------------------------
# Developer Management Portal
# -------------------------------------------------------------------

# ===================================================================
# TEMPORARY BENCHMARK & STRESS-TEST GENERATOR (SAFE TO REMOVE)
# Used exclusively for testing system speed, indexing, and capacity.
# Can be safely deleted without affecting any core ERP logic.
# ===================================================================

_STRESS_FIRST_NAMES = [
    'Aarav', 'Vivaan', 'Aditya', 'Vihaan', 'Arjun', 'Sai', 'Reyansh', 'Ayaan', 'Krishna', 'Ishaan',
    'Shaurya', 'Atharva', 'Advik', 'Pranav', 'Advaith', 'Aaryan', 'Dhruv', 'Kabir', 'Ritvik', 'Darsh',
    'Saanvi', 'Aanya', 'Aadhya', 'Aaradhya', 'Ananya', 'Pari', 'Anika', 'Navya', 'Angel', 'Diya',
    'Myra', 'Sara', 'Ira', 'Avani', 'Riya', 'Prisha', 'Aditi', 'Kiara', 'Kavya', 'Siya',
    'Rohan', 'Sneha', 'Tanvi', 'Om', 'Sagar', 'Akshay', 'Pooja', 'Neha', 'Pratik', 'Mayur'
]

_STRESS_LAST_NAMES = [
    'Sharma', 'Verma', 'Patil', 'Deshmukh', 'Jadhav', 'Pawar', 'Kulkarni', 'Shinde', 'Chavan', 'More',
    'Gaikwad', 'Bhosale', 'Kadam', 'Sawant', 'Mane', 'Kamble', 'Kale', 'Gore', 'Sutawane', 'Tambe',
    'Rathod', 'Giri', 'Thakur', 'Bangar', 'Suryavanshi', 'Chaudhari', 'Patel', 'Shah', 'Mehta', 'Gupta'
]

_STRESS_STANDARDS = [
    '8th Foundation', '9th Foundation', '10th Board State', '10th Board CBSE',
    '11th - CET', '11th - NEET', '11th - JEE Main',
    '12th - CET', '12th - NEET', '12th - JEE Advanced',
    'Repeaters Batch - NEET', 'Crash Course'
]

_STRESS_PAYMENT_MODES = ['UPI', 'CASH', 'BANK_TRANSFER', 'CHEQUE']


def execute_stress_generation(total_count, mode='both'):
    """
    High-performance bulk generator for dummy students and payments.
    Optimized for testing database limits, pagination, and system capacity.
    """
    import random
    branch = Branch.objects.filter(is_active=True).first() or Branch.objects.first()
    session = AcademicSession.objects.filter(is_current=True).first() or AcademicSession.objects.first()

    if not branch or not session:
        return 0, 0, "Error: Active Branch or Academic Session missing in database."

    start_time = time.time()
    created_students = 0
    created_payments = 0
    base_num = int(time.time()) % 1000000

    batch_size = 2000

    if mode in ['both', 'students']:
        created_so_far = 0
        now = timezone.now()
        while created_so_far < total_count:
            chunk_size = min(batch_size, total_count - created_so_far)
            students = []
            admissions = []
            fee_plans = []
            payments = []

            for i in range(chunk_size):
                idx = created_so_far + i + 1
                uid = str(uuid.uuid4())
                adm_id = str(uuid.uuid4())
                fp_id = str(uuid.uuid4())
                fn = random.choice(_STRESS_FIRST_NAMES)
                ln = random.choice(_STRESS_LAST_NAMES)
                code = f"STRESS-SC-{base_num:06d}-{idx:06d}"
                roll = f"STR-{(base_num % 1000):03d}-{idx:06d}"
                std = random.choice(_STRESS_STANDARDS)
                reg_date = now - timedelta(days=random.randint(1, 180))

                # Student
                students.append(Student(
                    id=uid,
                    student_code=code,
                    full_name=f"{fn} {ln}",
                    parent_phone=f"91{random.randint(7000000000, 9999999999)}",
                    student_phone=f"91{random.randint(7000000000, 9999999999)}",
                    address=f"Plot {random.randint(1, 999)}, Station Road, Maharashtra",
                    created_at=reg_date
                ))

                # Admission
                admissions.append(StudentAdmission(
                    id=adm_id,
                    student_id=uid,
                    branch=branch,
                    session=session,
                    roll_number=roll,
                    standard=std,
                    admission_date=reg_date,
                    is_active=True,
                    created_at=reg_date
                ))

                # Fee Plan
                fee_amt = Decimal(random.choice([15000, 20000, 25000, 30000, 40000]))
                fee_plans.append(FeePlan(
                    id=fp_id,
                    admission_id=adm_id,
                    session=session,
                    total_fees=fee_amt,
                    total_discount=Decimal('0.00'),
                    net_payable=fee_amt,
                    created_at=reg_date
                ))

                # If mode is both, generate matching payment
                if mode == 'both':
                    pay_amt = Decimal(random.choice([5000, 10000, 15000, 20000]))
                    pay_date = reg_date + timedelta(days=random.randint(0, 15))
                    payments.append(Payment(
                        id=str(uuid.uuid4()),
                        student_id=uid,
                        branch=branch,
                        admission_id=adm_id,
                        session=session,
                        receipt_number=f"STRESS-REC-{base_num:06d}-{idx:06d}",
                        total_amount=pay_amt,
                        payment_date=pay_date,
                        payment_mode=random.choice(_STRESS_PAYMENT_MODES),
                        reference_number=f"UPI-{random.randint(100000000000, 999999999999)}",
                        notes="Capability testing dummy receipt",
                        is_reversed=False,
                        created_at=pay_date
                    ))

            with transaction.atomic():
                Student.objects.bulk_create(students, batch_size=chunk_size)
                StudentAdmission.objects.bulk_create(admissions, batch_size=chunk_size)
                FeePlan.objects.bulk_create(fee_plans, batch_size=chunk_size)
                if payments:
                    Payment.objects.bulk_create(payments, batch_size=chunk_size)

            created_so_far += chunk_size
            created_students += chunk_size
            if mode == 'both':
                created_payments += chunk_size

    elif mode == 'payments':
        import random
        # Generate payments for existing dummy test students (NEVER real client students)
        existing_students = list(Student.objects.filter(student_code__startswith='STRESS-').values_list('id', flat=True)[:5000])
        if not existing_students:
            return 0, 0, "No benchmark test students found. Please generate benchmark students first before generating test payments."

        created_so_far = 0
        now = timezone.now()
        while created_so_far < total_count:
            chunk_size = min(batch_size, total_count - created_so_far)
            payments = []
            for i in range(chunk_size):
                idx = created_so_far + i + 1
                sid = random.choice(existing_students)
                pay_amt = Decimal(random.randint(500, 25000))
                pay_date = now - timedelta(days=random.randint(0, 180))
                payments.append(Payment(
                    id=str(uuid.uuid4()),
                    student_id=sid,
                    branch=branch,
                    session=session,
                    receipt_number=f"STRESS-REC-{base_num:06d}-{idx:06d}",
                    total_amount=pay_amt,
                    payment_date=pay_date,
                    payment_mode=random.choice(_STRESS_PAYMENT_MODES),
                    reference_number=f"UPI-{random.randint(100000000000, 999999999999)}",
                    notes="Capability testing dummy receipt",
                    is_reversed=False,
                    created_at=pay_date
                ))

            with transaction.atomic():
                Payment.objects.bulk_create(payments, batch_size=chunk_size)

            created_so_far += chunk_size
            created_payments += chunk_size

    elapsed = time.time() - start_time
    return created_students, created_payments, f"{elapsed:.2f}"


def execute_stress_cleanup():
    """
    Safely removes all dummy stress-test records without touching real client data.
    Strictly deletes in reverse foreign-key order to avoid RestrictedError.
    """
    stats = {'payments': 0, 'admissions': 0, 'students': 0, 'fee_plans': 0}
    with transaction.atomic():
        # 1. Allocations of dummy payments
        dummy_payments = Payment.objects.filter(
            Q(receipt_number__startswith='STRESS-') | Q(student__student_code__startswith='STRESS-')
        )
        PaymentAllocation.objects.filter(payment__in=dummy_payments).delete()

        # 2. Delete dummy payments
        deleted_p, _ = dummy_payments.delete()
        stats['payments'] = deleted_p

        # 3. Identify dummy students
        dummy_students = Student.objects.filter(student_code__startswith='STRESS-')
        dummy_admissions = StudentAdmission.objects.filter(
            Q(student__in=dummy_students) | Q(roll_number__startswith='STR-')
        )

        # 4. Delete fee plans & installments of dummy students
        fee_plans = FeePlan.objects.filter(admission__in=dummy_admissions)
        installments = Installment.objects.filter(fee_plan__in=fee_plans)
        PaymentAllocation.objects.filter(installment__in=installments).delete()
        installments.delete()
        FeeDiscount.objects.filter(fee_plan__in=fee_plans).delete()
        deleted_fp, _ = fee_plans.delete()
        stats['fee_plans'] = deleted_fp

        # 5. Delete dummy admissions
        deleted_adm, _ = dummy_admissions.delete()
        stats['admissions'] = deleted_adm

        # 6. Delete dummy students
        deleted_s, _ = dummy_students.delete()
        stats['students'] = deleted_s

    return stats
# ===================================================================
# END TEMPORARY BENCHMARK & STRESS-TEST GENERATOR
# ===================================================================

def developer_portal_view(request):
    """
    Super-administrative Developer Portal matching React DeveloperPortalPage.tsx.
    Restricted strictly to authenticated DEVELOPER role.
    """
    user_id = request.session.get('user_id')
    current_user = User.objects.filter(id=user_id, role='DEVELOPER', is_active=True).first()
    if not current_user:
        messages.error(request, "Access Denied: Developer privileges required.")
        return redirect('login')

    if request.method == 'POST':
        action = request.POST.get('action')

        # 1. Update License Validity / Status
        if action == 'update_license':
            is_active_val = request.POST.get('is_active') == 'true'
            developer_note = request.POST.get('developer_note', '').strip()
            expiry_date_input = (request.POST.get('expiry_date') or '').strip()
            extend_days = (request.POST.get('extend_days') or '').strip()

            # Calculate expiry in institute timezone
            local_tz = ZoneInfo(getattr(settings, 'TIME_ZONE', 'Asia/Kolkata'))
            expiry_str = None
            if extend_days:
                try:
                    days = int(extend_days)
                except (ValueError, TypeError):
                    messages.error(request, "Invalid extension duration. Please enter a whole number of days.")
                    return redirect('developer_portal')
                if days < 1 or days > 36500:
                    messages.error(request, "Extension days must be between 1 and 36500.")
                    return redirect('developer_portal')
                new_expiry = datetime.now(local_tz) + timedelta(days=days)
                expiry_str = new_expiry.isoformat()
            elif expiry_date_input:
                try:
                    parsed_d = datetime.strptime(expiry_date_input, '%Y-%m-%d').replace(
                        hour=23, minute=59, second=59, microsecond=999999, tzinfo=local_tz
                    )
                    expiry_str = parsed_d.isoformat()
                except ValueError:
                    messages.error(request, "Invalid license expiry date format. Expected YYYY-MM-DD.")
                    return redirect('developer_portal')

            if expiry_str:
                SystemSetting.objects.update_or_create(
                    key='license_expiry_date',
                    defaults={'value': expiry_str}
                )

            SystemSetting.objects.update_or_create(
                key='license_is_active',
                defaults={'value': 'true' if is_active_val else 'false'}
            )

            if 'developer_note' in request.POST:
                SystemSetting.objects.update_or_create(
                    key='license_developer_note',
                    defaults={'value': developer_note}
                )

            invalidate_license_cache()
            invalidate_global_context_cache()

            messages.success(request, "Software license configuration updated successfully.")
            return redirect('developer_portal')

        # 2. Reset User Password
        elif action == 'reset_password':
            target_user_id = request.POST.get('user_id')
            new_password = request.POST.get('new_password', '').strip()

            target_user = get_object_or_404(User, id=target_user_id)
            if len(new_password) < 6:
                messages.error(request, "Password must be at least 6 characters long.")
                return redirect('developer_portal')
            new_hash, new_salt = hash_password(new_password)
            target_user.password = new_hash
            target_user.salt = new_salt
            target_user.save()
            messages.success(request, f"Password successfully reset for @{target_user.username}!")
            return redirect('developer_portal')

        # 3. Benchmark Dummy Data Generation (TEMPORARY FOR TESTING)
        elif action == 'generate_dummy_records':
            try:
                count_val = int(request.POST.get('count', 1000))
                count_val = max(1, min(count_val, 150000))
            except (ValueError, TypeError):
                count_val = 1000

            mode_val = request.POST.get('mode', 'both')
            if mode_val not in ['both', 'students', 'payments']:
                mode_val = 'both'

            num_s, num_p, elapsed_msg = execute_stress_generation(count_val, mode_val)
            messages.success(
                request,
                f"Generated {num_s:,} Dummy Students and {num_p:,} Dummy Payments in {elapsed_msg}s! "
                f"Ready for capability & stress testing."
            )
            return redirect('developer_portal')

        # 4. Clear Benchmark Dummy Data (TEMPORARY FOR TESTING)
        elif action == 'clear_dummy_records':
            cleanup_stats = execute_stress_cleanup()
            messages.success(
                request,
                f"Benchmark data wiped cleanly! Removed {cleanup_stats['students']:,} dummy students, "
                f"{cleanup_stats['admissions']:,} admissions, and {cleanup_stats['payments']:,} receipts. Real records untouched."
            )
            return redirect('developer_portal')

        # 5. WhatsApp Messaging Quota & Monetization Management
        elif action == 'update_whatsapp_quota':
            sub_action = request.POST.get('sub_action')
            rate_val = request.POST.get('rate_per_message', '0.40').strip()
            is_enforced = request.POST.get('is_enforced') == 'true'

            # Update rate (reject NaN, Inf, and negative rates)
            try:
                rate_dec = Decimal(rate_val)
                if not rate_dec.is_finite() or rate_dec < 0:
                    raise ValueError("Invalid negative or non-finite rate")
                rate_str = f"{rate_dec:.2f}"
            except Exception:
                rate_str = '0.40'

            with transaction.atomic():
                SystemSetting.objects.update_or_create(key='whatsapp_rate_per_message', defaults={'value': rate_str})
                SystemSetting.objects.update_or_create(key='whatsapp_credits_enforced', defaults={'value': 'true' if is_enforced else 'false'})

                bal_setting, _ = SystemSetting.objects.get_or_create(key='whatsapp_credits_balance', defaults={'value': '500'})
                bal_setting = SystemSetting.objects.select_for_update().get(key='whatsapp_credits_balance')
                try:
                    curr_bal = int(bal_setting.value or 0)
                except (ValueError, TypeError):
                    curr_bal = 0

                recharge_setting, _ = SystemSetting.objects.get_or_create(key='whatsapp_total_recharged_credits', defaults={'value': str(curr_bal)})
                recharge_setting = SystemSetting.objects.select_for_update().get(key='whatsapp_total_recharged_credits')
                try:
                    curr_total_recharge = int(recharge_setting.value or curr_bal)
                except (ValueError, TypeError):
                    curr_total_recharge = curr_bal

                if sub_action == 'set_balance':
                    try:
                        new_bal = max(0, int(request.POST.get('set_credits', curr_bal)))
                    except (ValueError, TypeError):
                        new_bal = curr_bal
                    bal_setting.value = str(new_bal)
                    bal_setting.save(update_fields=['value'])
                    if new_bal > curr_bal:
                        recharge_setting.value = str(curr_total_recharge + (new_bal - curr_bal))
                        recharge_setting.save(update_fields=['value'])
                    messages.success(request, f"WhatsApp message balance successfully set to {new_bal:,} credits.")

                elif sub_action == 'add_credits':
                    try:
                        add_amt = max(0, int(request.POST.get('add_credits', 0)))
                    except (ValueError, TypeError):
                        add_amt = 0
                    new_bal = curr_bal + add_amt
                    bal_setting.value = str(new_bal)
                    bal_setting.save(update_fields=['value'])
                    recharge_setting.value = str(curr_total_recharge + add_amt)
                    recharge_setting.save(update_fields=['value'])
                    messages.success(request, f"Added {add_amt:,} credits! New WhatsApp balance is {new_bal:,} messages.")

                elif sub_action == 'reset_sent_counter':
                    SystemSetting.objects.update_or_create(key='whatsapp_messages_sent_count', defaults={'value': '0'})
                    messages.success(request, "Total messages sent counter was reset to 0.")

                else:
                    messages.success(request, "WhatsApp messaging quota and pricing settings updated.")

            invalidate_global_context_cache()
            return redirect('developer_portal')

    # Gather data for Developer Portal
    license_status = get_license_status()
    all_users = User.objects.all().order_by('role', 'username')

    # WhatsApp Messaging Quota & Monetization Metrics
    settings_map = get_cached_settings_dict()
    try:
        quota_bal = int(settings_map.get('whatsapp_credits_balance', 500))
    except (ValueError, TypeError):
        quota_bal = 500

    try:
        quota_rate = Decimal(settings_map.get('whatsapp_rate_per_message', '0.40'))
    except Exception:
        quota_rate = Decimal('0.40')

    quota_enforced = settings_map.get('whatsapp_credits_enforced', 'true') != 'false'

    try:
        quota_sent = int(settings_map.get('whatsapp_messages_sent_count', 0))
    except (ValueError, TypeError):
        quota_sent = 0

    try:
        quota_total_recharged = int(settings_map.get('whatsapp_total_recharged_credits', quota_bal))
    except (ValueError, TypeError):
        quota_total_recharged = quota_bal

    quota_billed_amount = quota_sent * quota_rate

    whatsapp_quota = {
        'balance': quota_bal,
        'rate': quota_rate,
        'enforced': quota_enforced,
        'sent_count': quota_sent,
        'total_recharged': quota_total_recharged,
        'billed_amount': quota_billed_amount,
    }

    stats = {
        'students_count': Student.objects.count(),
        'admissions_count': StudentAdmission.objects.count(),
        'payments_count': Payment.objects.count(),
        'expenses_count': Expense.objects.count(),
        'courses_count': Course.objects.count(),
        'branches_count': Branch.objects.count(),
        # Benchmark temporary counts
        'dummy_students_count': Student.objects.filter(student_code__startswith='STRESS-').count(),
        'dummy_payments_count': Payment.objects.filter(receipt_number__startswith='STRESS-').count(),
    }

    context = {
        'license': license_status,
        'users': all_users,
        'stats': stats,
        'whatsapp_quota': whatsapp_quota,
    }
    return render(request, 'developer_portal.html', context)


# -------------------------------------------------------------------
# Dashboard & Core Workspace Views
# -------------------------------------------------------------------

def format_relative_activity_time(dt):
    """Formats an activity datetime to a relative human-readable label."""
    if not dt:
        return ''
    now = timezone.localtime()
    dt_local = timezone.localtime(dt) if timezone.is_aware(dt) else dt
    diff_sec = int((now - dt_local).total_seconds())
    diff_min = diff_sec // 60
    time_str = dt_local.strftime('%I:%M %p')

    if 0 <= diff_sec < 60:
        return 'Just now'
    if 1 <= diff_min < 60:
        return f"{diff_min}m ago ({time_str})"
    if dt_local.date() == now.date():
        return f"Today at {time_str}"
    if dt_local.date() == (now.date() - timedelta(days=1)):
        return f"Yesterday at {time_str}"
    return dt_local.strftime('%d %b %Y • %I:%M %p')


def clean_referer_url(referer, strip_params=None, request=None):
    """
    Cleans URL parameters (such as branch_id, session_id, page) from referer URL
    and rejects off-host / external redirects so switching branch/session stays local.
    """
    if not referer:
        return '/app/'
    try:
        if request is not None and not url_has_allowed_host_and_scheme(
            referer,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return '/app/'
        parsed = urlparse(referer)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        if strip_params:
            for p in strip_params:
                qs.pop(p, None)
        new_query = urlencode(qs, doseq=True)
        path = '/' + (parsed.path or '').lstrip('/')
        if path == '/' or not parsed.path:
            path = '/app/'
        return urlunparse(('', '', path, '', new_query, ''))
    except Exception:
        return '/app/'


def get_active_scope(request):
    """
    Centralized data isolation resolver across the entire application.
    Resolves currently active (branch_id, session_id, active_branch, active_session).
    """
    current_user = _resolve_current_user(request)

    # 1. Branch Resolution (fail closed if a restricted manager has no active branch)
    if current_user and current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        active_branch = Branch.objects.filter(id=current_user.branch_id, is_active=True).first() if current_user.branch_id else None
        branch_id = str(active_branch.id) if active_branch else '00000000-0000-0000-0000-000000000000'
    else:
        branch_id = request.GET.get('branch_id')
        if branch_id is None:
            branch_id = request.session.get('selected_branch_id', 'ALL')

        active_branch = None
        if branch_id and branch_id != 'ALL':
            active_branch = Branch.objects.filter(id=branch_id, is_active=True).first()
            if not active_branch:
                branch_id = 'ALL'

    # 2. Session Resolution
    session_id = request.GET.get('session_id')
    if session_id is None or session_id == 'CURRENT':
        session_id = request.session.get('selected_session_id')
        if not session_id:
            curr = AcademicSession.objects.filter(is_current=True, isActive=True).first()
            if curr:
                session_id = str(curr.id)
                if current_user:
                    request.session['selected_session_id'] = session_id
            else:
                session_id = 'ALL'

    active_session = None
    if session_id and session_id != 'ALL':
        active_session = AcademicSession.objects.filter(id=session_id).first()
        if not active_session:
            curr = AcademicSession.objects.filter(is_current=True, isActive=True).first()
            if curr:
                session_id = str(curr.id)
                active_session = curr
                if current_user:
                    request.session['selected_session_id'] = session_id
            else:
                session_id = 'ALL'

    return branch_id, session_id, active_branch, active_session


def is_user_authorized_for_branch(user, branch_id) -> bool:
    """Checks if the authenticated user is authorized for the given branch ID."""
    if not user or not getattr(user, 'is_active', False):
        return False
    if user.is_developer or user.is_class_owner:
        return True
    if user.is_branch_manager and has_permission(user, 'restricted_to_assigned_branch'):
        if not user.branch_id or not branch_id:
            return False
        return str(user.branch_id) == str(branch_id)
    return True


def is_user_authorized_for_student(user, student) -> bool:
    """
    Guarantees strict cross-branch isolation:
    - Unauthenticated callers are always denied.
    - Developers & Class Owners have unrestricted oversight across all branches.
    - Branch Managers restricted to their assigned branch cannot access or mutate students from other branches.
    """
    if not user or not getattr(user, 'is_active', False) or not student:
        return False
    if user.is_developer or user.is_class_owner:
        return True
    if user.is_branch_manager and has_permission(user, 'restricted_to_assigned_branch'):
        if not user.branch_id:
            return False
        return student.admissions.filter(branch_id=user.branch_id).exists()
    return True


def _is_branch_restricted(user) -> bool:
    """Return True when the authenticated user is a branch manager bound to a single branch."""
    if not user or not getattr(user, 'is_active', False):
        return False
    if getattr(user, 'is_developer', False) or getattr(user, 'is_class_owner', False):
        return False
    return bool(user.is_branch_manager and has_permission(user, 'restricted_to_assigned_branch'))


def _toggle_student_archive_for_user(student, current_user):
    """
    Archive or reactivate a student's enrollments within the caller's authorized branch scope
    and immediately invalidate cached student and financial views.
    """
    target_qs = student.admissions.all()
    if _is_branch_restricted(current_user):
        target_qs = target_qs.filter(branch_id=current_user.branch_id) if current_user.branch_id else student.admissions.none()
    has_active = target_qs.filter(is_active=True).exists()
    new_active = not has_active
    target_qs.update(is_active=new_active)
    invalidate_student_cache(student.id)
    invalidate_financial_cache()
    return new_active, ("reactivated" if new_active else "archived")


def dashboard_view(request):
    """
    Main Executive Dashboard View.
    100% visual and logical parity with React DashboardPage.tsx:
    - Scope Banner & Fast Action Buttons
    - Row 1: Today's Financial Movement (Collections, Expenses, Net Liquid, Overdue Dues)
    - Row 2: Session Cumulative Macro Metrics (Expected Fees, Collected, Outstanding, Active Students)
    - Row 3: Monthly Financial Trend Chart (Past 6 Months Collections vs Expenses) & Live Activity Feed
    - Row 4: Multi-Branch Performance Comparison (when All Branches selected)
    """
    # 1. Resolve Active Scope (Branch & Session)
    selected_branch_id, selected_session_id, active_branch, active_session = get_active_scope(request)

    is_all_branches = (selected_branch_id == 'ALL')
    is_all_sessions = (selected_session_id == 'ALL')

    # 2. Base Querysets with Scope Isolation
    admissions_qs = StudentAdmission.objects.filter(is_active=True).select_related('student', 'branch', 'session', 'fee_plan')
    payments_qs = Payment.objects.filter(is_reversed=False).select_related('student', 'branch', 'session')
    expenses_qs = Expense.objects.select_related('category', 'branch').all()

    if not is_all_branches:
        admissions_qs = admissions_qs.filter(branch_id=selected_branch_id)
        payments_qs = payments_qs.filter(branch_id=selected_branch_id)
        expenses_qs = expenses_qs.filter(branch_id=selected_branch_id)

    if not is_all_sessions and active_session:
        admissions_qs = admissions_qs.filter(session_id=active_session.id)
        payments_qs = payments_qs.filter(session_id=active_session.id)
        sess_end = _session_end_dt(active_session)
        if active_session.start_date and sess_end:
            expenses_qs = expenses_qs.filter(expense_date__range=[active_session.start_date, sess_end])
        else:
            expenses_qs = expenses_qs.none()

    now = timezone.localtime()
    today_date = now.date()

    # Fail-Safe High-Performance Dashboard Metric Caching
    dash_cache_key = build_cache_key(
        'dashboard',
        f"dash_{selected_branch_id}_{selected_session_id}_{today_date}"
    )
    metrics = safe_cache_get(dash_cache_key)

    if metrics is None:
        # 3. Today's Inflows, Outflows & Net Movement
        start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end_of_today = now.replace(hour=23, minute=59, second=59, microsecond=999999)

        today_payments = payments_qs.filter(payment_date__range=[start_of_today, end_of_today])
        today_collections = today_payments.aggregate(tot=Sum('total_amount'))['tot'] or MONEY_ZERO

        today_expenses_list = expenses_qs.filter(expense_date__range=[start_of_today, end_of_today])
        today_expenses = today_expenses_list.aggregate(tot=Sum('amount'))['tot'] or MONEY_ZERO
        today_net_movement = today_collections - today_expenses

        # 4. Month's Inflows, Outflows & Net Movement
        start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        next_m = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
        end_of_month = (next_m - timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=999999)

        month_payments = payments_qs.filter(payment_date__range=[start_of_month, end_of_month])
        month_collections = month_payments.aggregate(tot=Sum('total_amount'))['tot'] or MONEY_ZERO

        month_expenses_list = expenses_qs.filter(expense_date__range=[start_of_month, end_of_month])
        month_expenses = month_expenses_list.aggregate(tot=Sum('amount'))['tot'] or MONEY_ZERO
        month_net_movement = month_collections - month_expenses

        # 5. Session Cumulative Macro Metrics
        active_students_count = admissions_qs.count()
        plan_expected_fees = FeePlan.objects.filter(admission__in=admissions_qs).aggregate(tot=Sum('net_payable'))['tot'] or MONEY_ZERO
        # Fee-plan collection metrics must strictly correspond to active admissions in scope (tuition portion only)
        current_fee_payments_qs = payments_qs.filter(admission__in=admissions_qs)
        plan_collected_fees = current_fee_payments_qs.aggregate(
            tot=Coalesce(Sum(F('total_amount') - F('extra_charge_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
        )['tot'] or MONEY_ZERO

        # Historical / Carried-forward dues within active scope
        prev_dues_scope = PreviousSessionDue.objects.filter(student__admissions__in=admissions_qs).distinct()
        if not is_all_sessions and active_session:
            prev_dues_scope = prev_dues_scope.filter(current_session_id=active_session.id)
        if not is_all_branches:
            prev_dues_scope = prev_dues_scope.filter(student__admissions__branch_id=selected_branch_id).distinct()
        prev_dues_agg = prev_dues_scope.aggregate(tot_out=Sum('outstanding_amount'), tot_col=Sum('collected_amount'))
        prev_outstanding = prev_dues_agg['tot_out'] or MONEY_ZERO
        prev_collected = prev_dues_agg['tot_col'] or MONEY_ZERO
        prev_pending = max(MONEY_ZERO, prev_outstanding - prev_collected)

        if is_all_sessions:
            # In All-Sessions scope, historical FeePlans already encompass all primary agreed fees.
            # Carried dues (PreviousSessionDue) are intra-session transfers; adding them would double-count carried debt.
            tuition_expected_fees = plan_expected_fees
            tuition_collected_fees = plan_collected_fees
        else:
            tuition_expected_fees = plan_expected_fees + prev_outstanding
            tuition_collected_fees = plan_collected_fees + prev_collected

        # Calculate true pending fees across active student accounts (never netting one student's surplus against another's debt)
        paid_per_adm = dict(
            current_fee_payments_qs.values('admission_id').annotate(
                tot=Coalesce(Sum(F('total_amount') - F('extra_charge_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
            ).values_list('admission_id', 'tot')
        )
        plan_pending_fees = sum(
            (max(MONEY_ZERO, fp.net_payable - paid_per_adm.get(fp.admission_id, MONEY_ZERO))
             for fp in FeePlan.objects.filter(admission__in=admissions_qs)),
            MONEY_ZERO
        )
        tuition_pending_fees = plan_pending_fees if is_all_sessions else (plan_pending_fees + prev_pending)

        dash_ex_data = _get_scoped_extra_charges_data(
            branch_id=selected_branch_id,
            session_id=selected_session_id,
            target_session=active_session if (not is_all_sessions and active_session) else None,
        )
        extra_expected_fees = dash_ex_data['summary']['totalBilled']
        extra_collected_fees = dash_ex_data['summary']['totalPaid']
        extra_pending_fees = dash_ex_data['summary']['totalPending']

        total_expected_fees = tuition_expected_fees + extra_expected_fees
        total_collected_fees = tuition_collected_fees + extra_collected_fees
        total_pending_fees = tuition_pending_fees + extra_pending_fees

        # 6. Installments Due Today & Overdue Dues
        due_today_student_ids = set()
        due_today_amount = MONEY_ZERO
        overdue_student_ids = set()
        overdue_amount = MONEY_ZERO

        installments = Installment.objects.filter(
            fee_plan__admission__in=admissions_qs
        ).select_related('fee_plan', 'fee_plan__admission').prefetch_related('allocations__payment')

        for inst in installments:
            adm_id = inst.fee_plan.admission_id
            adm_pending = max(MONEY_ZERO, inst.fee_plan.net_payable - paid_per_adm.get(adm_id, MONEY_ZERO))
            # STRICT RULE: Cleared students must never appear as overdue
            if adm_pending <= MONEY_ZERO:
                continue

            paid = sum(a.allocated_amount for a in inst.allocations.all() if not a.payment.is_reversed)
            bal = min(max(MONEY_ZERO, inst.amount_due - paid), adm_pending)
            if bal > 0 and inst.due_date:
                inst_date = timezone.localtime(inst.due_date).date() if timezone.is_aware(inst.due_date) else inst.due_date.date()
                if inst_date == today_date:
                    due_today_student_ids.add(inst.fee_plan.admission.student_id)
                    due_today_amount += bal
                elif inst_date < today_date:
                    overdue_student_ids.add(inst.fee_plan.admission.student_id)
                    overdue_amount += bal

        # Include overdue / due-today Extra Charges & Prior Dues so Dashboard matches Fees Dues Register
        for ch in dash_ex_data.get('charges', []):
            ch_bal = max(MONEY_ZERO, (ch.amount or MONEY_ZERO) - (ch.paid_amount or MONEY_ZERO))
            if ch_bal <= MONEY_ZERO:
                continue
            ch_dt = ch.charge_date or ch.created_at
            ch_date = (timezone.localtime(ch_dt).date() if timezone.is_aware(ch_dt) else ch_dt.date()) if ch_dt else today_date
            if ch_date < today_date:
                overdue_student_ids.add(ch.student_id)
                overdue_amount += ch_bal
            elif ch_date == today_date:
                due_today_student_ids.add(ch.student_id)
                due_today_amount += ch_bal

        for pd in prev_dues_scope:
            pd_bal = max(MONEY_ZERO, (pd.outstanding_amount or MONEY_ZERO) - (pd.collected_amount or MONEY_ZERO))
            if pd_bal > MONEY_ZERO:
                overdue_student_ids.add(pd.student_id)
                overdue_amount += pd_bal

        due_today_count = len(due_today_student_ids)
        overdue_count = len(overdue_student_ids)

        # 7. Monthly Financial Trend (Past 6 Months)
        monthly_trend = []
        max_trend_val = 1.0

        for i in range(5, -1, -1):
            year = now.year
            month = now.month - i
            while month <= 0:
                month += 12
                year -= 1

            m_start = timezone.make_aware(datetime(year, month, 1, 0, 0, 0))
            if month == 12:
                next_month_start = timezone.make_aware(datetime(year + 1, 1, 1, 0, 0, 0))
            else:
                next_month_start = timezone.make_aware(datetime(year, month + 1, 1, 0, 0, 0))
            m_end = next_month_start - timedelta(microseconds=1)

            m_label = m_start.strftime('%b %y')

            m_coll_filter = Payment.objects.filter(is_reversed=False, payment_date__range=[m_start, m_end])
            m_exp_filter = Expense.objects.filter(expense_date__range=[m_start, m_end])

            if not is_all_branches:
                m_coll_filter = m_coll_filter.filter(branch_id=selected_branch_id)
                m_exp_filter = m_exp_filter.filter(branch_id=selected_branch_id)

            if not is_all_sessions and active_session:
                m_coll_filter = m_coll_filter.filter(session_id=active_session.id)
                sess_end_dt = _session_end_dt(active_session)
                if active_session.start_date and sess_end_dt:
                    if m_end < active_session.start_date or m_start > sess_end_dt:
                        m_exp_filter = m_exp_filter.none()
                    else:
                        m_exp_filter = m_exp_filter.filter(
                            expense_date__gte=max(m_start, active_session.start_date),
                            expense_date__lte=min(m_end, sess_end_dt)
                        )
                else:
                    m_exp_filter = m_exp_filter.none()

            m_coll = m_coll_filter.aggregate(tot=Sum('total_amount'))['tot'] or MONEY_ZERO
            m_exp = m_exp_filter.aggregate(tot=Sum('amount'))['tot'] or MONEY_ZERO
            max_trend_val = max(float(max_trend_val), float(m_coll), float(m_exp))

            monthly_trend.append({
                'month': m_label,
                'month_short': m_start.strftime('%b'),
                'month_full': m_start.strftime('%B %Y'),
                'collections': float(m_coll),
                'expenses': float(m_exp),
                'net': float(m_coll - m_exp),
            })

        trend_total_collections = sum(m['collections'] for m in monthly_trend)
        trend_total_expenses = sum(m['expenses'] for m in monthly_trend)
        trend_net_movement = trend_total_collections - trend_total_expenses
        trend_has_data = (trend_total_collections > 0 or trend_total_expenses > 0)

        # Normalized percentages for responsive SVG/CSS chart
        max_trend_float = float(max_trend_val) if max_trend_val else 1.0
        for mt in monthly_trend:
            mt['coll_pct'] = round((mt['collections'] / max_trend_float) * 85, 1) if max_trend_float > 0 else 0
            mt['exp_pct'] = round((mt['expenses'] / max_trend_float) * 85, 1) if max_trend_float > 0 else 0

        # 8. Live Recent Transactions Feed (Latest 10 Actions)
        recent_payments = Payment.objects.select_related('student', 'branch').all()
        recent_expenses = Expense.objects.select_related('category', 'branch').all()

        if not is_all_branches:
            recent_payments = recent_payments.filter(branch_id=selected_branch_id)
            recent_expenses = recent_expenses.filter(branch_id=selected_branch_id)

        if not is_all_sessions and active_session:
            recent_payments = recent_payments.filter(session_id=active_session.id)
            sess_end_dt = _session_end_dt(active_session)
            if active_session.start_date and sess_end_dt:
                recent_expenses = recent_expenses.filter(
                    expense_date__gte=active_session.start_date,
                    expense_date__lte=sess_end_dt
                )
            else:
                recent_expenses = recent_expenses.none()

        recent_payments = recent_payments.annotate(
            _sort_dt=Coalesce('reversed_at', 'created_at', 'payment_date')
        ).order_by('-_sort_dt')[:15]
        recent_expenses = recent_expenses.order_by('-created_at')[:15]

        merged_activity = []
        for p in recent_payments:
            act_dt = p.reversed_at if (p.is_reversed and p.reversed_at) else (p.created_at or p.payment_date)
            merged_activity.append({
                'id': p.id,
                'type': 'FEE_REVERSAL' if p.is_reversed else 'FEE_COLLECTION',
                'title': f"Fee Reversed: {p.student.full_name}" if p.is_reversed else f"Fee: {p.student.full_name}",
                'subtitle': f"Receipt: {p.receipt_number} ({p.payment_mode}) • {p.reversal_reason}" if p.is_reversed else f"Receipt: {p.receipt_number} ({p.payment_mode})",
                'amount': p.total_amount,
                'timestamp': act_dt,
                'time_display': format_relative_activity_time(act_dt),
                'branch_name': p.branch.name if p.branch else 'Main Center',
                'payment_mode': p.payment_mode,
                'student_id': p.student_id,
                'is_income': not p.is_reversed,
                'is_reversed': p.is_reversed,
            })

        for e in recent_expenses:
            act_dt = e.created_at or e.expense_date
            merged_activity.append({
                'id': e.id,
                'type': 'EXPENSE',
                'title': f"Expense: {e.description}",
                'subtitle': f"Category: {e.category.name if e.category else 'General'} ({e.payment_mode}{(' • ' + e.vendor) if e.vendor else ''})",
                'amount': e.amount,
                'timestamp': act_dt,
                'time_display': format_relative_activity_time(act_dt),
                'branch_name': e.branch.name if e.branch else 'Main Center',
                'payment_mode': e.payment_mode,
                'student_id': None,
                'is_income': False,
                'is_reversed': False,
            })

        merged_activity.sort(key=lambda x: x['timestamp'] or timezone.now(), reverse=True)
        recent_transactions = merged_activity[:10]

        # 9. Multi-Branch Consolidated Performance Comparison
        branch_comparison = []
        if is_all_branches:
            active_branches = list(Branch.objects.filter(is_active=True).order_by('name'))
            seen_prev_due_ids = set()
            for b in active_branches:
                b_adms = StudentAdmission.objects.filter(branch=b, is_active=True)
                if not is_all_sessions and active_session:
                    b_adms = b_adms.filter(session=active_session)
                b_plan_expected = FeePlan.objects.filter(admission__in=b_adms).aggregate(tot=Sum('net_payable'))['tot'] or MONEY_ZERO
                b_prev_dues_qs = PreviousSessionDue.objects.filter(student__admissions__in=b_adms).distinct()
                if not is_all_sessions and active_session:
                    b_prev_dues_qs = b_prev_dues_qs.filter(current_session_id=active_session.id)
                b_prev_dues = [d for d in b_prev_dues_qs if d.id not in seen_prev_due_ids]
                seen_prev_due_ids.update(d.id for d in b_prev_dues)
                b_prev_out = sum((d.outstanding_amount for d in b_prev_dues), MONEY_ZERO)
                b_prev_col = sum((d.collected_amount for d in b_prev_dues), MONEY_ZERO)
                b_prev_pend = max(MONEY_ZERO, b_prev_out - b_prev_col)

                # Match macro KPIs: All-Sessions avoids double-counting carried debt already in historical FeePlans
                b_expected = b_plan_expected if is_all_sessions else (b_plan_expected + b_prev_out)

                b_payments = Payment.objects.filter(branch=b, is_reversed=False)
                if not is_all_sessions and active_session:
                    b_payments = b_payments.filter(session=active_session)

                b_plan_tuition_col = b_payments.filter(admission__in=b_adms).aggregate(
                    tot=Coalesce(Sum(F('total_amount') - F('extra_charge_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
                )['tot'] or MONEY_ZERO
                b_tuition_col = b_plan_tuition_col if is_all_sessions else (b_plan_tuition_col + b_prev_col)
                b_extra_receipted = b_payments.aggregate(
                    tot=Coalesce(Sum('extra_charge_amount'), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
                )['tot'] or MONEY_ZERO

                # Calculate true pending dues for this branch's active admissions
                b_paid_map = dict(
                    b_payments.filter(admission__in=b_adms).values('admission_id').annotate(
                        tot=Coalesce(Sum(F('total_amount') - F('extra_charge_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
                    ).values_list('admission_id', 'tot')
                )
                b_plan_pending = sum(
                    (max(MONEY_ZERO, fp.net_payable - b_paid_map.get(fp.admission_id, MONEY_ZERO))
                     for fp in FeePlan.objects.filter(admission__in=b_adms)),
                    MONEY_ZERO
                )
                b_ex_info = dash_ex_data['branchMap'].get(b.id, {})
                b_collections = b_tuition_col + b_extra_receipted + b_ex_info.get('legacy_paid', MONEY_ZERO)
                b_pending_dues = (b_plan_pending if is_all_sessions else (b_plan_pending + b_prev_pend)) + b_ex_info.get('pending', MONEY_ZERO)

                b_expenses_q = Expense.objects.filter(branch=b)
                b_sess_end_dt = _session_end_dt(active_session) if (not is_all_sessions and active_session) else None
                if not is_all_sessions and active_session and active_session.start_date and b_sess_end_dt:
                    b_expenses_q = b_expenses_q.filter(expense_date__range=[active_session.start_date, b_sess_end_dt])
                elif not is_all_sessions and active_session and (not active_session.start_date or not b_sess_end_dt):
                    b_expenses_q = b_expenses_q.none()
                b_expenses = b_expenses_q.aggregate(tot=Sum('amount'))['tot'] or MONEY_ZERO

                branch_comparison.append({
                    'branch_id': b.id,
                    'branch_name': b.name,
                    'branch_code': b.code,
                    'active_students': b_adms.count(),
                    'total_collections': b_collections,
                    'total_expenses': b_expenses,
                    'net_movement': b_collections - b_expenses,
                    'pending_dues': b_pending_dues,
                })

        total_expenses_all = expenses_qs.aggregate(tot=Sum('amount'))['tot'] or MONEY_ZERO

        metrics = {
            'today': {
                'collections': today_collections,
                'expenses': today_expenses,
                'net_movement': today_net_movement,
                'transaction_count': today_payments.count() + today_expenses_list.count(),
            },
            'month': {
                'collections': month_collections,
                'expenses': month_expenses,
                'net_movement': month_net_movement,
            },
            'session_stats': {
                'active_students_count': active_students_count,
                'total_expected_fees': total_expected_fees,
                'total_collected_fees': total_collected_fees,
                'total_pending_fees': total_pending_fees,
                'tuition_expected': tuition_expected_fees,
                'extra_expected': extra_expected_fees,
                'tuition_collected': tuition_collected_fees,
                'extra_collected': extra_collected_fees,
                'tuition_pending': tuition_pending_fees,
                'extra_pending': extra_pending_fees,
                'session_plan_pending': plan_pending_fees,
                'previous_dues_pending': prev_pending,
            },
            'dues': {
                'due_today_count': due_today_count,
                'due_today_amount': due_today_amount,
                'overdue_count': overdue_count,
                'overdue_amount': overdue_amount,
            },
            'monthly_trend': monthly_trend,
            'trend_summary': {
                'total_collections': trend_total_collections,
                'total_expenses': trend_total_expenses,
                'net_movement': trend_net_movement,
                'has_data': trend_has_data,
            },
            'recent_transactions': recent_transactions,
            'branch_comparison': branch_comparison,
            'total_students': active_students_count,
            'total_collections': total_collected_fees,
            'total_expenses': total_expenses_all,
            'total_dues': total_pending_fees,
        }
        safe_cache_set(dash_cache_key, metrics, TTL_DASHBOARD)

    context = {
        **metrics,
        'selected_branch': active_branch,
        'selected_session': active_session,
        'is_all_branches': is_all_branches,
        'is_all_sessions': is_all_sessions,
    }

    if request.GET.get('format') == 'json':
        # Serialize datetime objects for JSON
        serialized_recent = []
        for t in metrics['recent_transactions']:
            tc = dict(t)
            if 'timestamp' in tc and isinstance(tc['timestamp'], (datetime, timezone.datetime)):
                tc['timestamp'] = tc['timestamp'].isoformat()
            serialized_recent.append(tc)

        return JsonResponse({
            'today': {
                'collections': metrics['today']['collections'],
                'expenses': metrics['today']['expenses'],
                'netMovement': metrics['today']['net_movement'],
                'net_movement': metrics['today']['net_movement'],
                'transactionCount': metrics['today']['transaction_count'],
            },
            'month': {
                'collections': metrics['month']['collections'],
                'expenses': metrics['month']['expenses'],
                'netMovement': metrics['month']['net_movement'],
                'net_movement': metrics['month']['net_movement'],
            },
            'session': {
                'activeStudentsCount': metrics['session_stats']['active_students_count'],
                'totalExpectedFees': metrics['session_stats']['total_expected_fees'],
                'totalCollectedFees': metrics['session_stats']['total_collected_fees'],
                'totalPendingFees': metrics['session_stats']['total_pending_fees'],
            },
            'dues': {
                'dueTodayCount': metrics['dues']['due_today_count'],
                'dueTodayAmount': metrics['dues']['due_today_amount'],
                'overdueCount': metrics['dues']['overdue_count'],
                'overdueAmount': metrics['dues']['overdue_amount'],
            },
            'monthlyTrend': metrics['monthly_trend'],
            'trendSummary': {
                'totalCollections': metrics['trend_summary']['total_collections'],
                'totalExpenses': metrics['trend_summary']['total_expenses'],
                'netMovement': metrics['trend_summary']['net_movement'],
                'hasData': metrics['trend_summary']['has_data'],
            },
            'branchComparison': metrics['branch_comparison'],
            'recentTransactions': serialized_recent,
        })

    return render(request, 'dashboard.html', context)


def switch_branch_view(request, branch_id):
    current_user = _resolve_current_user(request)
    if not current_user:
        return redirect('login')

    if current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        branch_name = current_user.branch.name if current_user.branch else 'your assigned branch'
        messages.warning(request, f"Branch switching is restricted. You are assigned to {branch_name}.")
        referer = request.META.get('HTTP_REFERER', '/')
        return redirect(clean_referer_url(referer, strip_params=['branch_id', 'page'], request=request))

    if str(branch_id) == 'ALL':
        request.session['selected_branch_id'] = 'ALL'
    else:
        selected_b = Branch.objects.filter(id=branch_id, is_active=True).first()
        if selected_b:
            request.session['selected_branch_id'] = str(selected_b.id)
        else:
            messages.error(request, 'The selected branch is not active or does not exist.')
    referer = request.META.get('HTTP_REFERER', '/')
    return redirect(clean_referer_url(referer, strip_params=['branch_id', 'page'], request=request))


def switch_session_view(request, session_id):
    current_user = _resolve_current_user(request)
    if not current_user:
        return redirect('login')

    if session_id == 'ALL':
        request.session['selected_session_id'] = 'ALL'
    else:
        selected = AcademicSession.objects.filter(id=session_id, isActive=True).first()
        if selected:
            request.session['selected_session_id'] = str(selected.id)
        else:
            messages.error(request, 'The selected academic session is not active or no longer exists.')
    referer = request.META.get('HTTP_REFERER', '/')
    return redirect(clean_referer_url(referer, strip_params=['session_id', 'page'], request=request))


@require_POST
def toggle_sidebar_view(request):
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    collapsed = not request.session.get('is_sidebar_collapsed', False)
    request.session['is_sidebar_collapsed'] = collapsed
    return JsonResponse({'is_collapsed': collapsed})


@require_GET
def quick_search_api_view(request):
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not has_permission(current_user, 'can_view_students'):
        return JsonResponse({'error': 'Access Denied'}, status=403)

    q = request.GET.get('q', '').strip()
    if not q:
        return JsonResponse([], safe=False)

    branch_id, session_id, active_branch, active_session = get_active_scope(request)

    search_cache_key = build_cache_key('search', f"qs_{branch_id}_{session_id}_{q.lower()}")
    cached_results = safe_cache_get(search_cache_key)
    if cached_results is not None:
        return JsonResponse(cached_results, safe=False)

    admissions = StudentAdmission.objects.filter(is_active=True).select_related(
        'student', 'branch', 'session', 'fee_plan'
    ).prefetch_related('payments', 'student__extra_charges')

    if branch_id and branch_id != 'ALL':
        admissions = admissions.filter(branch_id=branch_id)

    if session_id and session_id != 'ALL':
        admissions = admissions.filter(session_id=session_id)

    terms = q.split()
    for term in terms:
        admissions = admissions.filter(
            Q(student__full_name__icontains=term) |
            Q(roll_number__icontains=term) |
            Q(student__student_code__icontains=term) |
            Q(student__parent_phone__icontains=term) |
            Q(standard__icontains=term)
        )

    results = []
    for adm in admissions[:15]:
        st = adm.student
        net_payable = adm.fee_plan.net_payable if hasattr(adm, 'fee_plan') else MONEY_ZERO
        paid = sum((p.tuition_amount for p in adm.payments.all() if not p.is_reversed), MONEY_ZERO)
        by_adm_ex, _, _ = _partition_student_extra_charges(st, [adm], st.extra_charges.all())
        _, _, ex_pend = _sum_extra_charges(by_adm_ex.get(adm.id, []))
        pending = max(MONEY_ZERO, net_payable - paid) + ex_pend

        results.append({
            'id': st.id,
            'admission_id': adm.id,
            'full_name': st.full_name,
            'roll_number': adm.roll_number,
            'student_code': st.student_code,
            'standard': adm.standard,
            'branch_name': adm.branch.name,
            'photo_url': st.photo_url or '',
            'pending_fees': pending,
        })

    safe_cache_set(search_cache_key, results, TTL_SEARCH)
    return JsonResponse(results, safe=False)


# -------------------------------------------------------------------
# Navigation Placeholders
# -------------------------------------------------------------------

def placeholder_view(request, title="Section Under Development"):
    return render(request, 'placeholder.html', {'title': title})

def generate_student_code():
    year = timezone.localtime().year
    for _ in range(30):
        code = f"SC-{year}-{1000 + secrets.randbelow(9000)}"
        if not Student.objects.filter(student_code=code).exists():
            return code
    for _ in range(30):
        code = f"SC-{year}-{100000 + secrets.randbelow(900000)}"
        if not Student.objects.filter(student_code=code).exists():
            return code
    return f"SC-{year}-{uuid.uuid4().hex[:8].upper()}"


def extract_branch_code(branch) -> str:
    """
    Extracts a clean, short branch code (e.g., 'VAI', 'CC', 'EB', 'MAIN').
    Strips test suffixes like '_TEST_STEP14_REPORTS' and ensures uppercase alphanumeric.
    """
    if not branch:
        return 'MAIN'

    code = getattr(branch, 'code', None)
    if code and str(code).strip():
        c = str(code).strip().upper()
        if '_' in c:
            c = c.split('_')[0]
        c = re.sub(r'[^A-Z0-9]', '', c)
        if c:
            return c[:6]

    name = getattr(branch, 'name', None)
    if name and str(name).strip():
        n = str(name).strip().upper()
        if '_' in n:
            n = n.split('_')[0]
        n = re.sub(r'[^A-Z0-9]', '', n)
        if n:
            return n[:4]

    return 'MAIN'


def generate_next_roll_number(branch=None, session=None) -> str:
    """
    Generates a sequential short roll number in format: <branchcode>-<rollnumber>
    e.g. VAI-1, VAI-2, CC-1
    """
    if not branch:
        branch = (
            Branch.objects.filter(is_active=True).order_by('name').first()
            or Branch.objects.first()
        )
    if not branch:
        return "SC-1"

    branch_code = extract_branch_code(branch)
    if session:
        qs = StudentAdmission.objects.filter(branch=branch, session=session)
    else:
        qs = StudentAdmission.objects.filter(branch=branch)
    session_rolls = set(qs.values_list('roll_number', flat=True))

    max_num = 0
    pattern = re.compile(rf'^{re.escape(branch_code)}-(\d+)$', re.IGNORECASE)
    for roll in session_rolls:
        if roll:
            m = pattern.match(str(roll).strip())
            if m:
                try:
                    num = int(m.group(1))
                    if num > max_num:
                        max_num = num
                except ValueError:
                    pass

    next_num = max_num + 1
    while f"{branch_code}-{next_num}" in session_rolls:
        next_num += 1

    return f"{branch_code}-{next_num}"


def api_next_roll_number_view(request):
    """
    Returns the next auto-suggested roll number in short branchcode-rollnumber format (e.g. VAI-1).
    Query parameters:
    - branch_id: UUID or ID of the selected branch
    - session_id: UUID or ID of the selected session (optional)
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not (has_permission(current_user, 'can_view_students') or has_permission(current_user, 'can_add_students')):
        return JsonResponse({'error': 'Access Denied'}, status=403)

    branch_id = request.GET.get('branch_id')
    session_id = request.GET.get('session_id')

    branch = None
    if current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        branch = Branch.objects.filter(id=current_user.branch_id, is_active=True).first() if current_user.branch_id else None
    else:
        if branch_id and branch_id != 'ALL':
            branch = Branch.objects.filter(id=branch_id).first()
        if not branch:
            scope_b_id, _, scope_b, _ = get_active_scope(request)
            branch = scope_b or Branch.objects.filter(is_active=True).first()

    session = None
    if session_id and session_id != 'ALL':
        session = AcademicSession.objects.filter(id=session_id).first()

    suggested_roll = generate_next_roll_number(branch, session)
    return JsonResponse({
        'roll_number': suggested_roll,
        'branch_code': extract_branch_code(branch),
    })


def students_list_view(request):
    """
    Student Directory, Search, Advanced Filtering, and Admission Workflow matching StudentsPage.tsx.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_view_students'):
        messages.error(request, "Access Denied: You do not have permission to view students.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action')

        # 1. New Student Admission
        if action == 'create':
            if not has_permission(current_user, 'can_add_students'):
                messages.error(request, "Access Denied: You do not have permission to register new students.")
                return redirect('students_list')
            full_name = request.POST.get('full_name', '').strip()[:200]
            roll_number = request.POST.get('roll_number', '').strip()[:50]
            standard = request.POST.get('standard', '').strip()[:150]
            branch_id = request.POST.get('branch_id', '').strip()
            session_id = request.POST.get('session_id', '').strip()
            parent_phone = request.POST.get('parent_phone', '').strip()[:50]
            student_phone = (request.POST.get('student_phone', '').strip()[:50]) or None
            address = request.POST.get('address', '').strip() or None
            total_fees_str = request.POST.get('total_fees', '').strip()
            due_date_str = request.POST.get('due_date', '').strip()

            if not full_name or not parent_phone:
                messages.error(request, "Full student name and parent phone are required.")
                return redirect('students_list')

            scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)

            # Resolve branch (strictly enforce assigned branch for Branch Managers)
            if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
                branch = Branch.objects.filter(id=current_user.branch_id, is_active=True).first()
            else:
                branch = None
                if branch_id and branch_id != 'ALL':
                    branch = Branch.objects.filter(id=branch_id, is_active=True).first()
                if not branch:
                    branch = scope_b or Branch.objects.filter(is_active=True).first()
            if not branch:
                messages.error(request, "No active branch found. Please create a branch first.")
                return redirect('students_list')

            # Resolve session
            session = None
            if session_id and session_id != 'ALL':
                session = AcademicSession.objects.filter(id=session_id, isActive=True).first()
            if not session:
                session = scope_s or AcademicSession.objects.filter(is_current=True, isActive=True).first()
            if not session:
                messages.error(request, "No academic session found. Please configure a session first.")
                return redirect('students_list')

            user_provided_roll = bool(roll_number)
            if not roll_number:
                roll_number = generate_next_roll_number(branch, session)
            elif StudentAdmission.objects.filter(branch=branch, session=session, roll_number=roll_number).exists():
                messages.error(request, f"Roll number '{roll_number}' already exists in {branch.name} for session {session.name}.")
                return redirect('students_list')

            try:
                total_fees = parse_non_negative_money(total_fees_str)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('students_list')

            try:
                due_datetime = parse_form_date(
                    due_date_str,
                    default=timezone.now() + timedelta(days=30),
                )
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('students_list')

            # Photo upload (strictly validated image)
            photo_url = None
            if request.FILES.get('photo'):
                try:
                    photo_url, _ = _save_validated_image_upload(
                        request.FILES['photo'],
                        subdir='photos',
                        filename_prefix='photo-new',
                        allowed_exts=ALLOWED_PHOTO_EXTS,
                        max_bytes=5 * 1024 * 1024,
                        max_dim=800,
                        generate_thumb=False,
                    )
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('students_list')

            admission = None
            student = None
            max_attempts = 4
            for attempt in range(max_attempts):
                try:
                    with transaction.atomic():
                        # Serialize admission creation per branch inside atomic block for PG roll safety
                        Branch.objects.select_for_update().filter(id=branch.id).first()
                        if not user_provided_roll:
                            roll_number = generate_next_roll_number(branch, session)
                        elif StudentAdmission.objects.filter(branch=branch, session=session, roll_number=roll_number).exists():
                            raise _ValidationAbort(f"Roll number '{roll_number}' already exists in {branch.name} for session {session.name}.")

                        # Create Student
                        student = Student.objects.create(
                            student_code=generate_student_code(),
                            full_name=full_name,
                            parent_phone=parent_phone,
                            student_phone=student_phone,
                            address=address,
                            photo_url=photo_url,
                        )

                        # Create StudentAdmission
                        admission = StudentAdmission.objects.create(
                            student=student,
                            branch=branch,
                            session=session,
                            roll_number=roll_number,
                            standard=standard or 'Class 10',
                            admission_date=timezone.now(),
                            is_active=True,
                        )

                        # Create FeePlan
                        fee_plan = FeePlan.objects.create(
                            admission=admission,
                            session=session,
                            total_fees=total_fees,
                            total_discount=MONEY_ZERO,
                            net_payable=total_fees,
                        )

                        # Create initial Installment
                        Installment.objects.create(
                            fee_plan=fee_plan,
                            installment_no=1,
                            label='Session Fee',
                            due_date=due_datetime,
                            amount_due=total_fees,
                        )
                    break
                except _ValidationAbort as vexc:
                    _delete_media_file_by_url(photo_url, defer_commit=False)
                    messages.error(request, str(vexc))
                    return redirect('students_list')
                except IntegrityError:
                    if attempt < max_attempts - 1:
                        continue
                    _delete_media_file_by_url(photo_url, defer_commit=False)
                    messages.error(request, f"Roll number '{roll_number}' conflict occurred. Please try again.")
                    return redirect('students_list')

            # Automatic WhatsApp Welcome / Admission Confirmation Dispatch
            inst_settings = get_institute_settings_dict()
            auto_admission = (
                inst_settings.get('whatsapp_enabled', 'true') != 'false' and
                inst_settings.get('whatsapp_admission_auto', 'true') != 'false'
            )
            target_phone = student.parent_phone or student.student_phone
            whatsapp_dispatched = False
            if auto_admission and target_phone:
                b_brand = get_branch_branding(branch)
                adm_msg = build_admission_whatsapp_message(
                    institute_name=b_brand['class_name'],
                    student_name=student.full_name,
                    student_code=student.student_code or '',
                    roll_number=admission.roll_number or '',
                    standard=admission.standard or '',
                    session_name=session.name if session else '',
                    branch_name=b_brand['branch_name'],
                    total_fees=float(total_fees),
                    helpline=b_brand['phone'] or inst_settings.get('whatsapp_sender_phone', '+91 98814 65883')
                )
                disp_res = dispatch_whatsapp_message(
                    recipient=target_phone,
                    message=adm_msg,
                    message_type='ADMISSION_NOTICE',
                    recipient_name=student.full_name,
                    entity_id=student.student_code or admission.roll_number,
                    sent_by=request.current_user.name if hasattr(request, 'current_user') and request.current_user else 'Staff'
                )
                whatsapp_dispatched = disp_res.get('success', False)

            if whatsapp_dispatched:
                messages.success(
                    request,
                    f"Student '{student.full_name}' admitted successfully into {branch.name} ({admission.standard})! "
                    f"📱 Welcome WhatsApp alert dispatched to +{target_phone}."
                )
            else:
                messages.success(request, f"Student '{student.full_name}' admitted successfully into {branch.name} ({admission.standard})!")
            return redirect('student_detail', student_id=student.id)

        # 2. Toggle Archive / Active Status
        elif action == 'toggle_archive':
            if not has_permission(current_user, 'can_edit_students'):
                messages.error(request, "Access Denied: You do not have permission to archive or reactivate students.")
                return redirect('students_list')
            student_id = request.POST.get('student_id')
            student = get_object_or_404(Student, id=student_id)
            if not is_user_authorized_for_student(current_user, student):
                messages.error(request, "Access Denied: You cannot modify students outside your assigned branch.")
                return redirect('students_list')
            _, status_word = _toggle_student_archive_for_user(student, current_user)
            messages.success(request, f"Student '{student.full_name}' has been {status_word} successfully.")
            return redirect('students_list')

        # 3. Permanent Cascade Delete
        elif action == 'delete':
            if not has_permission(current_user, 'can_delete_students'):
                messages.error(request, "Access Denied: You do not have permission to delete student records.")
                return redirect('students_list')
            student_id = request.POST.get('student_id')
            student = get_object_or_404(Student, id=student_id)
            if not is_user_authorized_for_student(current_user, student):
                messages.error(request, "Access Denied: You cannot delete students outside your assigned branch.")
                return redirect('students_list')
            name = student.full_name
            photo_to_remove = student.photo_url

            active_payments = student.payments.filter(is_reversed=False)
            if active_payments.exists():
                tot_p = sum((p.total_amount for p in active_payments), MONEY_ZERO)
                messages.error(
                    request,
                    f"Financial Protection Guard: Cannot permanently delete student '{name}' because {active_payments.count()} "
                    f"active payment receipt(s) totaling ₹{tot_p:,.0f} are on record. "
                    "In compliance with accounting standards, receipts cannot be deleted. Please refund/void the receipts first or mark the student as Archived."
                )
                return redirect('students_list')

            # Cascade delete related records cleanly inside transaction (payments before RESTRICT previous_dues)
            with transaction.atomic():
                for adm in student.admissions.all():
                    if hasattr(adm, 'fee_plan'):
                        fp = adm.fee_plan
                        for inst in fp.installments.all():
                            inst.allocations.all().delete()
                        fp.installments.all().delete()
                        fp.discounts.all().delete()
                        fp.delete()
                    adm.payments.all().delete()
                student.payments.all().delete()
                student.previous_dues.all().delete()
                student.admissions.all().delete()
                student.delete()

            _delete_media_file_by_url(photo_to_remove, defer_commit=False)

            messages.success(request, f"Student '{name}' and all associated fee records were permanently deleted.")
            return redirect('students_list')

    # GET: Filter and assemble student list
    branch_id, session_id, active_branch, active_session = get_active_scope(request)

    try:
        page_size = int(request.GET.get('page_size', 25))
        if page_size not in (10, 25, 50, 100, 250, 500):
            page_size = 25
    except (TypeError, ValueError):
        page_size = 25

    try:
        page_num = int(request.GET.get('page', 1))
    except (TypeError, ValueError):
        page_num = 1

    standard_filter = request.GET.get('standard', 'ALL')
    status_filter = request.GET.get('status', 'true')
    fee_status_filter = request.GET.get('fee_status', 'ALL')
    search_q = request.GET.get('q', '').strip()

    admissions_qs = StudentAdmission.objects.select_related(
        'student', 'branch', 'session'
    )

    if branch_id and branch_id != 'ALL':
        admissions_qs = admissions_qs.filter(branch_id=branch_id)

    if session_id and session_id != 'ALL':
        admissions_qs = admissions_qs.filter(session_id=session_id)

    if standard_filter and standard_filter != 'ALL':
        admissions_qs = admissions_qs.filter(standard=standard_filter)

    if status_filter == 'true':
        admissions_qs = admissions_qs.filter(is_active=True)
    elif status_filter == 'false':
        admissions_qs = admissions_qs.filter(is_active=False)

    if search_q:
        terms = search_q.split()
        for term in terms:
            admissions_qs = admissions_qs.filter(
                Q(student__full_name__icontains=term) |
                Q(roll_number__icontains=term) |
                Q(student__student_code__icontains=term) |
                Q(student__parent_phone__icontains=term) |
                Q(student__student_phone__icontains=term) |
                Q(standard__icontains=term)
            )

    if fee_status_filter and fee_status_filter != 'ALL':
        paid_subquery = Coalesce(
            Subquery(
                Payment.objects.filter(
                    admission=OuterRef('pk'),
                    is_reversed=False
                ).values('admission').annotate(
                    tot=Sum(F('total_amount') - F('extra_charge_amount'))
                ).values('tot')[:1],
                output_field=DecimalField(max_digits=12, decimal_places=2)
            ),
            Value(Decimal('0.00'), output_field=DecimalField(max_digits=12, decimal_places=2))
        )
        ex_tot_sq = Coalesce(
            Subquery(
                StudentExtraCharge.objects.filter(
                    Q(admission=OuterRef('pk')) | Q(admission__isnull=True, student=OuterRef('student_id'), session=OuterRef('session_id'))
                ).values('student').annotate(tot=Sum('amount')).values('tot')[:1],
                output_field=DecimalField(max_digits=12, decimal_places=2)
            ),
            Value(Decimal('0.00'), output_field=DecimalField(max_digits=12, decimal_places=2))
        )
        ex_paid_sq = Coalesce(
            Subquery(
                StudentExtraCharge.objects.filter(
                    Q(admission=OuterRef('pk')) | Q(admission__isnull=True, student=OuterRef('student_id'), session=OuterRef('session_id'))
                ).values('student').annotate(tot=Sum('paid_amount')).values('tot')[:1],
                output_field=DecimalField(max_digits=12, decimal_places=2)
            ),
            Value(Decimal('0.00'), output_field=DecimalField(max_digits=12, decimal_places=2))
        )
        admissions_qs = admissions_qs.annotate(
            _paid_tot=paid_subquery,
            _plan_net=Coalesce(
                F('fee_plan__net_payable'),
                Value(Decimal('0.00'), output_field=DecimalField(max_digits=12, decimal_places=2))
            ),
            _ex_tot=ex_tot_sq,
            _ex_paid=ex_paid_sq,
        ).annotate(
            _comb_agreed=F('_plan_net') + F('_ex_tot'),
            _comb_paid=F('_paid_tot') + F('_ex_paid'),
        )
        unass_pending_q = Q(
            extra_charges__admission__isnull=True,
            extra_charges__amount__gt=F('extra_charges__paid_amount'),
        )
        if branch_id and branch_id != 'ALL':
            unass_pending_q &= Q(extra_charges__branch_id=branch_id)
        if session_id and session_id != 'ALL':
            unass_pending_q &= (Q(extra_charges__session_id=session_id) | Q(extra_charges__session__isnull=True))
        unpaid_unass_students = Student.objects.filter(unass_pending_q)

        if fee_status_filter == 'PAID':
            admissions_qs = admissions_qs.filter(
                Q(_comb_paid__gte=F('_comb_agreed'), _comb_agreed__gt=0) | Q(_comb_agreed=0)
            ).exclude(student__in=unpaid_unass_students)
        elif fee_status_filter == 'PARTIAL':
            admissions_qs = admissions_qs.filter(
                _comb_paid__gt=0,
                _comb_paid__lt=F('_comb_agreed')
            )
        elif fee_status_filter == 'UNPAID':
            admissions_qs = admissions_qs.filter(
                _comb_paid__lte=0,
                _comb_agreed__gt=0
            )
        elif fee_status_filter == 'HAS_DUES':
            if session_id and session_id != 'ALL':
                prev_due_students = Student.objects.filter(
                    previous_dues__current_session_id=session_id,
                    previous_dues__outstanding_amount__gt=F('previous_dues__collected_amount')
                )
            else:
                prev_due_students = Student.objects.filter(
                    previous_dues__outstanding_amount__gt=F('previous_dues__collected_amount')
                )
            admissions_qs = admissions_qs.filter(
                Q(_comb_agreed__gt=F('_comb_paid')) |
                Q(student__in=prev_due_students) |
                Q(student__in=unpaid_unass_students)
            )

    admissions_qs = admissions_qs.order_by('-created_at')

    # 1. Fast Database-Level Metric Aggregations
    total_count = admissions_qs.count()
    # Fast cached subquery aggregates (eliminates repeated full-table scans on pagination)
    kpi_cache_key = build_cache_key(
        'students',
        f"kpis_v3_{branch_id}_{session_id}_{standard_filter}_{search_q}_{status_filter}_{fee_status_filter}"
    )
    cached_kpis = safe_cache_get(kpi_cache_key)

    if cached_kpis is not None:
        (
            total_session_fees,
            total_session_paid,
            total_session_pending,
            total_overall_pending,
            active_count,
            archived_count,
        ) = cached_kpis
    else:
        if status_filter == 'true':
            active_count = total_count
            archived_count = 0
        elif status_filter == 'false':
            active_count = 0
            archived_count = total_count
        else:
            active_count = admissions_qs.filter(is_active=True).count()
            archived_count = max(0, total_count - active_count)

        matching_adm_ids = list(admissions_qs.values_list('id', flat=True))
        matching_student_ids = list(admissions_qs.values_list('student_id', flat=True).distinct())

        tot_session_fees_agg = FeePlan.objects.filter(admission_id__in=matching_adm_ids).aggregate(tot=Sum('net_payable'))['tot'] or MONEY_ZERO
        sess_paid_map = dict(
            Payment.objects.filter(admission_id__in=matching_adm_ids, is_reversed=False)
            .values('admission_id')
            .annotate(tot=Coalesce(Sum(F('total_amount') - F('extra_charge_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))))
            .values_list('admission_id', 'tot')
        )
        tot_session_paid_agg = sum(sess_paid_map.values(), MONEY_ZERO)
        sess_plan_rows = FeePlan.objects.filter(admission_id__in=matching_adm_ids).values_list('admission_id', 'net_payable')
        sess_tuition_pending = sum(
            (max(MONEY_ZERO, (np or MONEY_ZERO) - sess_paid_map.get(aid, MONEY_ZERO)) for aid, np in sess_plan_rows),
            MONEY_ZERO,
        )

        ex_session_q = Q(admission_id__in=matching_adm_ids)
        unass_q = Q(admission__isnull=True, student_id__in=matching_student_ids)
        if branch_id and branch_id != 'ALL':
            unass_q &= Q(branch_id=branch_id)
        if session_id and session_id != 'ALL':
            unass_q &= (Q(session_id=session_id) | Q(session__isnull=True))
        sc_ex_agg = StudentExtraCharge.objects.filter(ex_session_q | unass_q).aggregate(
            tot_b=Coalesce(Sum('amount'), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
            tot_p=Coalesce(Sum('paid_amount'), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
        )
        sc_ex_b = sc_ex_agg['tot_b'] or MONEY_ZERO
        sc_ex_p = sc_ex_agg['tot_p'] or MONEY_ZERO
        sess_ex_pending = StudentExtraCharge.objects.filter(
            (ex_session_q | unass_q),
            amount__gt=F('paid_amount'),
        ).aggregate(
            pend=Coalesce(Sum(F('amount') - F('paid_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
        )['pend'] or MONEY_ZERO

        total_session_fees = tot_session_fees_agg + sc_ex_b
        total_session_paid = tot_session_paid_agg + sc_ex_p
        total_session_pending = sess_tuition_pending + sess_ex_pending

        # Multi-session overall pending (per-record clamped, branch-scoped & matching-student scoped when filtered)
        is_row_filtered = bool(search_q or standard_filter != 'ALL' or fee_status_filter != 'ALL' or status_filter != 'true')
        all_adms_qs = StudentAdmission.objects.filter(is_active=True)
        if branch_id and branch_id != 'ALL':
            all_adms_qs = all_adms_qs.filter(branch_id=branch_id)
        if is_row_filtered:
            all_adms_qs = all_adms_qs.filter(student_id__in=matching_student_ids)
        all_adm_id_list = list(all_adms_qs.values_list('id', flat=True))
        all_paid_map = dict(
            Payment.objects.filter(admission_id__in=all_adm_id_list, is_reversed=False)
            .values('admission_id')
            .annotate(tot=Coalesce(Sum(F('total_amount') - F('extra_charge_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))))
            .values_list('admission_id', 'tot')
        )
        all_plan_rows = FeePlan.objects.filter(admission_id__in=all_adm_id_list).values_list('admission_id', 'net_payable')
        all_sess_pending = sum(
            (max(MONEY_ZERO, (np or MONEY_ZERO) - all_paid_map.get(aid, MONEY_ZERO)) for aid, np in all_plan_rows),
            MONEY_ZERO,
        )

        prev_dues_qs = PreviousSessionDue.objects.filter(outstanding_amount__gt=F('collected_amount'))
        if branch_id and branch_id != 'ALL':
            prev_dues_qs = prev_dues_qs.filter(student__admissions__branch_id=branch_id).distinct()
        if is_row_filtered:
            prev_dues_qs = prev_dues_qs.filter(student_id__in=matching_student_ids)
        all_prev_pending = prev_dues_qs.aggregate(
            pend=Coalesce(Sum(F('outstanding_amount') - F('collected_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
        )['pend'] or MONEY_ZERO

        all_ex_qs = StudentExtraCharge.objects.filter(
            Q(admission__is_active=True) | Q(admission__isnull=True),
            amount__gt=F('paid_amount'),
        )
        if branch_id and branch_id != 'ALL':
            all_ex_qs = all_ex_qs.filter(Q(admission__branch_id=branch_id) | Q(admission__isnull=True, branch_id=branch_id))
        if is_row_filtered:
            all_ex_qs = all_ex_qs.filter(student_id__in=matching_student_ids)
        all_ex_pending = all_ex_qs.aggregate(
            pend=Coalesce(Sum(F('amount') - F('paid_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
        )['pend'] or MONEY_ZERO
        total_overall_pending = all_sess_pending + all_prev_pending + all_ex_pending

        safe_cache_set(
            kpi_cache_key,
            (
                total_session_fees,
                total_session_paid,
                total_session_pending,
                total_overall_pending,
                active_count,
                archived_count,
            ),
            TTL_STUDENTS,
        )

    # EXPORT HANDLING BEFORE PAGE SLICING (Exports ALL filtered rows, not just page 1)
    export_type = request.GET.get('export')
    if export_type in ('excel', 'pdf'):
        if not has_permission(current_user, 'can_export_reports'):
            messages.error(request, "Access Denied: You do not have permission to export student records.")
            return HttpResponse("Access Denied: You do not have permission to export student records.", status=403)
        all_adm_ids = list(admissions_qs.values_list('id', flat=True))
        export_rows = _build_students_directory_rows(all_adm_ids, session_id)

        branch_name_label = 'All Branches'
        if branch_id and branch_id != 'ALL':
            b_match = Branch.objects.filter(id=branch_id).first()
            if b_match:
                branch_name_label = b_match.name

        session_name_label = 'All Sessions'
        if session_id and session_id != 'ALL':
            s_match = AcademicSession.objects.filter(id=session_id).first()
            if s_match:
                session_name_label = s_match.name

        meta = {
            'institute_name': 'Sutawane Classes Vaijapur',
            'branch_name': branch_name_label,
            'session_name': session_name_label,
            'records_count': len(export_rows),
            'session_pending_total': total_session_pending,
            'overall_pending_total': total_overall_pending,
        }
        today_str = timezone.localtime().strftime('%Y%m%d')

        if export_type == 'excel':
            xlsx_bytes = export_students_to_excel(export_rows, meta)
            filename = f"Students_Directory_{branch_name_label.replace(' ', '_')}_{today_str}.xlsx"
            response = HttpResponse(
                xlsx_bytes,
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response

        elif export_type == 'pdf':
            pdf_bytes = export_students_to_pdf(export_rows, meta)
            filename = f"Students_Directory_{branch_name_label.replace(' ', '_')}_{today_str}.pdf"
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response

    # 2. Database-Level Pagination (Only pulls requested page rows from database)
    paginator = Paginator(admissions_qs, page_size)
    try:
        page_obj = paginator.get_page(page_num)
    except Exception:
        page_obj = paginator.get_page(1)

    # 3. Optimized Page-Level Relation Fetching (Avoids SQL variable limit)
    page_adm_ids = [adm.id for adm in page_obj.object_list]
    students_data = _build_students_directory_rows(page_adm_ids, session_id)

    # Wrap page with computed row data
    page_obj.object_list = students_data

    courses = Course.objects.filter(is_active=True).order_by('sort_order', 'name')
    branches = Branch.objects.filter(is_active=True).order_by('name')
    sessions = AcademicSession.objects.filter(isActive=True).order_by('-start_date')

    # Auto-generate a suggested roll number for the admission modal in format: branchcode-rollnumber (e.g. VAI-1)
    target_branch = active_branch or branches.first()
    suggested_roll = generate_next_roll_number(target_branch, active_session)

    try:
        elided_page_range = list(paginator.get_elided_page_range(page_obj.number, on_each_side=2, on_ends=1))
    except Exception:
        elided_page_range = list(paginator.page_range)

    context = {
        'students_data': page_obj,
        'page_obj': page_obj,
        'total_count': total_count,
        'paginator': paginator,
        'elided_page_range': elided_page_range,
        'elided_ellipsis': paginator.ELLIPSIS,
        'metrics': {
            'total_count': total_count,
            'active_count': active_count,
            'archived_count': archived_count,
            'total_session_fees': total_session_fees,
            'total_session_paid': total_session_paid,
            'total_session_pending': total_session_pending,
            'total_overall_pending': total_overall_pending,
        },
        'courses': courses,
        'branches': branches,
        'sessions': sessions,
        'suggested_roll': suggested_roll,
        'filters': {
            'branch_id': branch_id,
            'session_id': session_id,
            'standard': standard_filter,
            'status': status_filter,
            'fee_status': fee_status_filter,
            'q': search_q,
            'page_size': page_size,
            'page': page_num,
        }
    }
    return render(request, 'students.html', context)


def student_detail_view(request, student_id):
    """
    Comprehensive Student Profile, Multi-Session Ledgers, Installments & Receipts matching StudentDetailPage.tsx.
    """
    student = get_object_or_404(Student, id=student_id)

    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_view_students'):
        messages.error(request, "Access Denied: You do not have permission to view students.")
        return redirect('dashboard')

    if not is_user_authorized_for_student(current_user, student):
        messages.error(request, "Access Denied: You are not authorized to view student records outside your assigned branch.")
        return redirect('students_list')

    if request.method == 'POST':
        action = request.POST.get('action')

        # Check edit permission for modification actions
        if action in ('update_profile', 'upload_photo', 'delete_photo', 'update_due_date', 'toggle_archive'):
            if not has_permission(current_user, 'can_edit_students'):
                messages.error(request, "Access Denied: You do not have permission to edit student details.")
                return redirect('student_detail', student_id=student.id)

        # 1. Update Bio & Admission Details
        if action == 'update_profile':
            full_name = request.POST.get('full_name', '').strip()[:200]
            parent_phone = request.POST.get('parent_phone', '').strip()[:50]
            student_phone = (request.POST.get('student_phone', '').strip()[:50]) or None
            address = request.POST.get('address', '').strip() or None
            roll_number = request.POST.get('roll_number', '').strip()[:50]
            standard = request.POST.get('standard', '').strip()[:150]

            if not full_name or not parent_phone:
                messages.error(request, "Full name and parent phone are required.")
                return redirect('student_detail', student_id=student.id)

            admission_id = request.POST.get('admission_id')
            current_adm = student.admissions.filter(id=admission_id).first() if admission_id else (
                student.admissions.filter(
                    **({'branch_id': current_user.branch_id} if _is_branch_restricted(current_user) else {}),
                    is_active=True,
                ).order_by('-created_at').first()
                or student.admissions.filter(
                    **({'branch_id': current_user.branch_id} if _is_branch_restricted(current_user) else {}),
                ).order_by('-created_at').first()
            )
            if current_adm and not is_user_authorized_for_branch(current_user, current_adm.branch_id):
                messages.error(request, "Access Denied: You cannot modify enrollment details outside your assigned branch.")
                return redirect('student_detail', student_id=student.id)

            try:
                with transaction.atomic():
                    if roll_number and current_adm:
                        locked_adm = StudentAdmission.objects.select_for_update().get(id=current_adm.id)
                        if roll_number != locked_adm.roll_number:
                            collision = StudentAdmission.objects.filter(
                                branch=locked_adm.branch,
                                session=locked_adm.session,
                                roll_number=roll_number
                            ).exclude(id=locked_adm.id).exists()
                            if collision:
                                raise _ValidationAbort(f"Roll number '{roll_number}' is already taken in this branch and session.")
                        locked_adm.roll_number = roll_number
                        if standard:
                            locked_adm.standard = standard
                        locked_adm.save()
                    elif current_adm and standard:
                        locked_adm = StudentAdmission.objects.select_for_update().get(id=current_adm.id)
                        locked_adm.standard = standard
                        locked_adm.save()

                    student.full_name = full_name
                    student.parent_phone = parent_phone
                    student.student_phone = student_phone
                    student.address = address
                    student.save()
            except _ValidationAbort as vexc:
                messages.error(request, str(vexc))
                return redirect('student_detail', student_id=student.id)
            except IntegrityError:
                messages.error(request, f"Roll number '{roll_number}' is already taken in this branch and session.")
                return redirect('student_detail', student_id=student.id)

            messages.success(request, f"Profile for '{student.full_name}' updated successfully.")
            return redirect('student_detail', student_id=student.id)

        # 2. Upload / Update Student Photograph
        elif action == 'upload_photo':
            if request.FILES.get('photo'):
                old_photo_url = student.photo_url
                had_photo = bool(old_photo_url)
                try:
                    new_photo_url, _ = _save_validated_image_upload(
                        request.FILES['photo'],
                        subdir='photos',
                        filename_prefix=f"photo-{student.id}",
                        allowed_exts=ALLOWED_PHOTO_EXTS,
                        max_bytes=5 * 1024 * 1024,
                        max_dim=800,
                        generate_thumb=False,
                    )
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('student_detail', student_id=student.id)
                student.photo_url = new_photo_url
                student.save(update_fields=['photo_url'])
                _delete_media_file_by_url(old_photo_url, defer_commit=False)
                msg = f"Profile photograph for '{student.full_name}' updated successfully." if had_photo else f"Profile photograph for '{student.full_name}' uploaded successfully."
                messages.success(request, msg)
            return redirect('student_detail', student_id=student.id)

        # 3. Delete Photo
        elif action == 'delete_photo':
            old_photo_url = student.photo_url
            student.photo_url = None
            student.save(update_fields=['photo_url'])
            _delete_media_file_by_url(old_photo_url, defer_commit=False)
            messages.success(request, f"Photograph for '{student.full_name}' has been deleted.")
            return redirect('student_detail', student_id=student.id)

        # 4. Update Fee Due Date
        elif action == 'update_due_date':
            installment_id = request.POST.get('installment_id')
            new_due_date = request.POST.get('due_date')
            if installment_id and new_due_date:
                inst = Installment.objects.select_related('fee_plan__admission').filter(
                    id=installment_id,
                    fee_plan__admission__student=student,
                ).first()
                if not inst:
                    messages.error(request, "Installment record not found for this student.")
                    return redirect('student_detail', student_id=student.id)
                if not is_user_authorized_for_branch(current_user, inst.fee_plan.admission.branch_id):
                    messages.error(request, "Access Denied: You cannot update installments outside your assigned branch.")
                    return redirect('student_detail', student_id=student.id)
                try:
                    inst.due_date = parse_form_date(new_due_date)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('student_detail', student_id=student.id)
                inst.save()
                messages.success(request, f"Fee due date updated to {new_due_date}.")
            return redirect('student_detail', student_id=student.id)

        # 5. Toggle Archive
        elif action == 'toggle_archive':
            if not has_permission(current_user, 'can_edit_students'):
                messages.error(request, "Access Denied: You do not have permission to archive or reactivate students.")
                return redirect('student_detail', student_id=student.id)
            _, status_word = _toggle_student_archive_for_user(student, current_user)
            messages.success(request, f"Student '{student.full_name}' {status_word} successfully.")
            return redirect('student_detail', student_id=student.id)

        # 6. Delete Student
        elif action == 'delete':
            if not has_permission(current_user, 'can_delete_students'):
                messages.error(request, "Access Denied: You do not have permission to delete student records.")
                return redirect('student_detail', student_id=student.id)

            active_payments = student.payments.filter(is_reversed=False)
            if active_payments.exists():
                tot_p = sum((p.total_amount for p in active_payments), MONEY_ZERO)
                messages.error(
                    request,
                    f"Financial Protection Guard: Cannot permanently delete student '{student.full_name}' because {active_payments.count()} "
                    f"active payment receipt(s) totaling ₹{tot_p:,.0f} are on record. "
                    "In compliance with accounting standards, receipts cannot be deleted. Please refund/void the receipts first or mark the student as Archived."
                )
                return redirect('student_detail', student_id=student.id)

            old_photo_url = student.photo_url
            with transaction.atomic():
                for adm in student.admissions.all():
                    if hasattr(adm, 'fee_plan'):
                        fp = adm.fee_plan
                        for inst in fp.installments.all():
                            inst.allocations.all().delete()
                        fp.installments.all().delete()
                        fp.discounts.all().delete()
                        fp.delete()
                    adm.payments.all().delete()
                student.payments.all().delete()
                student.previous_dues.all().delete()
                student.admissions.all().delete()
                student.delete()
            _delete_media_file_by_url(old_photo_url, defer_commit=False)
            messages.success(request, "Student and all linked records permanently deleted.")
            return redirect('students_list')

        # 6. Refund / Return Collected Payment
        elif action == 'refund_payment':
            if not has_permission(current_user, 'can_void_receipts'):
                messages.error(request, "Access Denied: You do not have permission to refund or reverse fee receipts.")
                return redirect(f"{request.path}?tab=payments")

            payment_id = request.POST.get('payment_id')
            refund_mode = request.POST.get('refund_mode', 'CASH').strip().upper()
            reversal_reason = request.POST.get('reversal_reason', '').strip()

            if not reversal_reason:
                messages.error(request, "A specific mandatory reason is required to refund/return collected fees.")
                return redirect(f"{request.path}?tab=payments")

            payment = get_object_or_404(Payment.objects.select_related('student', 'previous_due'), id=payment_id, student_id=student.id)
            if not is_user_authorized_for_branch(current_user, payment.branch_id):
                messages.error(request, "Access Denied: You cannot void receipts outside your assigned branch.")
                return redirect(f"{request.path}?tab=payments")
            if refund_mode not in VALID_PAYMENT_MODES:
                refund_mode = 'CASH'

            try:
                _reverse_payment_atomically(
                    payment.id, current_user, refund_mode, reversal_reason, student_id=student.id
                )
            except _ValidationAbort as vexc:
                messages.warning(request, str(vexc))
                return redirect(f"{request.path}?tab=payments")

            messages.success(
                request,
                f"Receipt #{payment.receipt_number} of ₹{payment.total_amount:,.0f} has been refunded/returned via {refund_mode}. "
                f"Student pending dues have been increased by ₹{payment.total_amount:,.0f}."
            )
            return redirect(f"{request.path}?tab=payments")

    # GET: Assemble full profile details
    admissions = student.admissions.select_related('branch', 'session', 'fee_plan').prefetch_related(
        'payments', 'fee_plan__installments', 'fee_plan__installments__allocations__payment', 'fee_plan__discounts'
    ).order_by('-created_at')

    admission_id = request.GET.get('admission_id')
    current_adm = None
    if admission_id:
        current_adm = admissions.filter(id=admission_id).first()

    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
    if not current_adm:
        if scope_s_id and scope_s_id != 'ALL':
            current_adm = admissions.filter(session_id=scope_s_id).first()
        if not current_adm and scope_b_id and scope_b_id != 'ALL':
            current_adm = admissions.filter(branch_id=scope_b_id).first()

    if not current_adm:
        current_adm = admissions.filter(is_active=True).first() or admissions.first()

    admissions_list = list(admissions)
    profile_fin = _build_student_profile_financials(
        student, current_adm=current_adm, admissions_list=admissions_list, scope_s_id=scope_s_id
    )
    fee_summary = profile_fin['fee_summary']
    previous_dues = profile_fin['previous_dues']
    fee_plan = getattr(current_adm, 'fee_plan', None) if current_adm else None
    tuition_pending = fee_summary['tuition_pending']

    # Installment schedule (strictly tracks Tuition milestones)
    installments_data = []
    next_due_date = None
    next_due_status = 'PAID'
    if fee_plan:
        for inst in sorted(fee_plan.installments.all(), key=lambda x: x.installment_no):
            paid = sum(a.allocated_amount for a in inst.allocations.all() if not a.payment.is_reversed)
            balance = max(MONEY_ZERO, inst.amount_due - paid)
            is_cleared = balance <= 0 or tuition_pending <= 0
            status = 'PAID' if is_cleared else inst.status
            if not is_cleared and next_due_date is None:
                next_due_date = inst.due_date
                next_due_status = status
            installments_data.append({
                'installment': inst,
                'paid': paid,
                'balance': balance,
                'status': status,
                'is_cleared': is_cleared,
            })

    # All student payment receipts (both active and refunded/reversed, excluding benchmark test records)
    all_payments = list(student.payments.exclude(
        receipt_number__startswith='STRESS-'
    ).exclude(
        notes__icontains='Capability testing dummy'
    ).select_related(
        'branch', 'session', 'admission', 'admission__fee_plan', 'previous_due', 'reversed_by', 'received_by', 'created_by'
    ).prefetch_related(
        'allocations__installment',
        'extra_charge_allocations__extra_charge__category',
        'admission__payments',
    ).order_by('-payment_date', '-created_at'))

    target_phone = student.parent_phone or student.student_phone

    for p in all_payments:
        if not p.is_reversed and target_phone:
            adm_payments = list(p.admission.payments.all()) if p.admission else None
            remaining_balance = get_payment_point_in_time_balance(p, admission_payments=adm_payments)

            target_branch = p.branch or (p.admission.branch if p.admission else None)
            b_brand = get_branch_branding(target_branch)
            p_session_name = (
                p.session.name if p.session else (p.admission.session.name if p.admission and p.admission.session else '')
            )
            other_dues, _, overall_pend = get_student_multi_session_dues_breakdown(
                student,
                exclude_admission_id=p.admission_id,
                exclude_previous_due_id=p.previous_due_id,
                current_balance=remaining_balance,
                include_unassigned_extra=bool(p.admission_id),
            )

            msg = build_receipt_whatsapp_message(
                institute_name=b_brand['class_name'],
                student_name=student.full_name,
                student_code=student.student_code or '',
                roll_number=p.admission.roll_number if p.admission else '',
                standard=p.admission.standard if p.admission else 'General',
                receipt_number=p.receipt_number,
                total_amount=p.total_amount,
                payment_date=timezone.localtime(p.payment_date).strftime('%d %B %Y') if p.payment_date else '',
                payment_mode=p.get_payment_mode_display() if hasattr(p, 'get_payment_mode_display') else p.payment_mode,
                reference_number=p.reference_number or '',
                remaining_balance=remaining_balance,
                branch_name=b_brand['branch_name'],
                helpline=b_brand['phone'],
                session_name=p_session_name,
                other_sessions_dues=other_dues,
                overall_pending=float(overall_pend),
            )
            p.whatsapp_url = generate_whatsapp_url(target_phone, msg)
        else:
            p.whatsapp_url = None

    courses = Course.objects.filter(is_active=True).order_by('sort_order', 'name')
    sessions = AcademicSession.objects.filter(isActive=True).order_by('-start_date')
    branches = Branch.objects.filter(is_active=True).order_by('name')

    extra_charge_categories = _get_extra_charge_categories_with_stats()
    extra_charges_list, extra_charges_summary = _serialize_student_extra_charges(student)

    context = {
        'student': student,
        'current_admission': current_adm,
        'all_admissions': admissions_list,
        'fee_summary': fee_summary,
        'installments_data': installments_data,
        'payments': all_payments,
        'previous_dues': previous_dues,
        'next_due_date': next_due_date,
        'next_due_status': next_due_status,
        'courses': courses,
        'sessions': sessions,
        'branches': branches,
        'extra_charge_categories': extra_charge_categories,
        'extra_charges_list': extra_charges_list,
        'extra_charges_summary': extra_charges_summary,
    }
    return render(request, 'student_detail.html', context)


# -------------------------------------------------------------
# Multi-Session Student Account Statement & Financial Ledger Views
# -------------------------------------------------------------

def student_statement_view(request, student_id):
    """
    Renders dedicated printable A4 HTML Student Account Statement & Batchwise Financial Ledger.
    """
    current_user = _resolve_current_user(request)
    if not has_permission(current_user, 'can_view_students'):
        messages.error(request, "Access Denied: You do not have permission to view student statements.")
        return redirect('dashboard')

    student = Student.objects.filter(id=student_id).first()
    if not student:
        messages.error(request, "Student not found.")
        return redirect('students_list')

    if not is_user_authorized_for_student(current_user, student):
        messages.error(request, "Access Denied: You are not authorized to view account statements outside your assigned branch.")
        return redirect('students_list')

    payload = build_student_ledger_payload(student_id)
    if not payload:
        messages.error(request, "Student ledger could not be generated.")
        return redirect('students_list')
    return render(request, 'student_ledger_print.html', payload)


def student_statement_pdf_view(request, student_id):
    """
    Exports official publication-grade Portrait A4 PDF for student account statement.
    """
    current_user = _resolve_current_user(request)
    if not (has_permission(current_user, 'can_view_students') and has_permission(current_user, 'can_export_reports')):
        messages.error(request, "Access Denied: You do not have permission to export student statements.")
        return HttpResponse("Access Denied: You do not have permission to export student statements.", status=403)

    student = Student.objects.filter(id=student_id).first()
    if not student:
        messages.error(request, "Student not found.")
        return redirect('students_list')

    if not is_user_authorized_for_student(current_user, student):
        messages.error(request, "Access Denied: You are not authorized to view account statements outside your assigned branch.")
        return redirect('students_list')

    payload = build_student_ledger_payload(student_id)
    if not payload:
        messages.error(request, "Student not found.")
        return redirect('students_list')

    pdf_bytes = export_student_ledger_pdf(payload)
    student_name = payload['student']['full_name'].replace(' ', '_')
    student_code = payload['student']['student_code']
    filename = f"Account_Statement_{student_code}_{student_name}.pdf"

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response


def student_statement_excel_view(request, student_id):
    """
    Exports comprehensive 3-sheet Excel workbook for student account statement.
    """
    current_user = _resolve_current_user(request)
    if not (has_permission(current_user, 'can_view_students') and has_permission(current_user, 'can_export_reports')):
        messages.error(request, "Access Denied: You do not have permission to export student statements.")
        return HttpResponse("Access Denied: You do not have permission to export student statements.", status=403)

    student = Student.objects.filter(id=student_id).first()
    if not student:
        messages.error(request, "Student not found.")
        return redirect('students_list')

    if not is_user_authorized_for_student(current_user, student):
        messages.error(request, "Access Denied: You are not authorized to view account statements outside your assigned branch.")
        return redirect('students_list')

    payload = build_student_ledger_payload(student_id)
    if not payload:
        messages.error(request, "Student not found.")
        return redirect('students_list')

    excel_bytes = export_student_ledger_excel(payload)
    student_name = payload['student']['full_name'].replace(' ', '_')
    student_code = payload['student']['student_code']
    filename = f"Account_Statement_{student_code}_{student_name}.xlsx"

    response = HttpResponse(
        excel_bytes,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


# -------------------------------------------------------------
# Student Academic Promotion Views (Individual & Batch)
# -------------------------------------------------------------

def suggest_next_standard(standard: str) -> str:
    """
    Standard progression mapping matching database courses and React flow.
    """
    if not standard:
        return ''
    mapping = {
        'Class 8': 'Class 9',
        'Class 9': 'Class 10',
        'Class 10': '11th - CET',
        '10th': '11th - CET',
        '10th-Board': '11th-Board',
        '10th Board': '11th-Board',
        'Class 11 Science': 'Class 12 Science',
        'Class 11 Commerce': 'Class 12 Commerce',
        'Class 11': 'Class 12',
        '11th - CET': '12th CET',
        '11th-CET': '12th CET',
        '11th CET': '12th CET',
        '11th-Board': '12th-Board',
        '11th Board': '12th-Board',
        '11th': '12th',
        'MHT-CET / JEE Foundation': 'MHT-CET / JEE Target Batch',
    }
    if standard in mapping:
        return mapping[standard]
    if '11th' in standard:
        return standard.replace('11th', '12th')
    if '11' in standard and '12' not in standard:
        return standard.replace('11', '12')
    return standard


def _compute_promotion_pending_dues(student, adm):
    """Return net tuition fees, tuition pending, extra pending, prior pending, and combined pending for promotion UI."""
    fee_plan = getattr(adm, 'fee_plan', None) if adm else None
    total_fees = fee_plan.net_payable if fee_plan else MONEY_ZERO
    paid_tuition = (
        sum((p.tuition_amount for p in adm.payments.filter(is_reversed=False)), MONEY_ZERO)
        if adm else MONEY_ZERO
    )
    tuition_pending = max(MONEY_ZERO, total_fees - paid_tuition)

    admissions_all = list(student.admissions.all()) if student else []
    by_adm_ex, unass_ex, _ = _partition_student_extra_charges(student, admissions_all)
    adm_ex = list(by_adm_ex.get(adm.id, [])) if adm else []
    latest_adm = sorted(admissions_all, key=lambda a: a.created_at, reverse=True)
    if (not adm and unass_ex) or (adm and latest_adm and latest_adm[0].id == adm.id):
        adm_ex = adm_ex + list(unass_ex)
    _, _, extra_pending = _sum_extra_charges(adm_ex)

    prior_qs = student.previous_dues.all() if student else PreviousSessionDue.objects.none()
    if adm and adm.session_id:
        prior_qs = prior_qs.filter(current_session_id=adm.session_id)
    prior_pending = sum((pd.pending_amount for pd in prior_qs), MONEY_ZERO)

    total_pending = (tuition_pending + extra_pending + prior_pending).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    return total_fees, tuition_pending, extra_pending, prior_pending, total_pending


def student_promotion_preview_view(request, student_id):
    """
    Live promotion preview endpoint for single student.
    Matches React /students/:id/promotion-preview and PromoteStudentModal.tsx.
    """
    student = get_object_or_404(Student, id=student_id)
    current_user = _resolve_current_user(request)

    if not has_permission(current_user, 'can_promote_students'):
        return HttpResponse("Access Denied: You do not have permission to promote students.", status=403)

    if not is_user_authorized_for_student(current_user, student):
        return HttpResponse("Access Denied: You are not authorized to view student records outside your assigned branch.", status=403)

    current_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.order_by('-created_at').first()

    # Dues calculation from current admission (Tuition + Extra Charges + Prior Dues)
    total_fees, current_tuition_pending, current_extra_pending, current_prior_pending, current_pending_due = _compute_promotion_pending_dues(student, current_adm)

    # Sessions
    sessions = list(AcademicSession.objects.filter(isActive=True).order_by('-start_date'))
    for s in sessions:
        s.is_current = bool(current_adm and s.id == current_adm.session_id)

    target_session_id = request.GET.get('target_session_id')
    target_session = None

    if target_session_id:
        target_session = AcademicSession.objects.filter(id=target_session_id).first()

    no_future_session = False
    if not target_session and sessions:
        # Prefer chronologically future session relative to current admission
        if current_adm and current_adm.session and current_adm.session.start_date:
            future_session = next((s for s in reversed(sessions) if s.start_date and s.start_date > current_adm.session.start_date), None)
            if future_session:
                target_session = future_session
            else:
                no_future_session = True

        if not target_session:
            # Fallback to session different from current admission session
            target_session = next((s for s in sessions if not current_adm or s.id != current_adm.session_id), sessions[0])

    existing_enrollments = [
        {
            'session_id': str(a.session_id),
            'session_name': a.session.name if a.session else '',
            'standard': a.standard or '',
        }
        for a in student.admissions.select_related('session').all()
    ]
    is_already_promoted = False
    existing_courses_in_target = (
        [e['standard'] for e in existing_enrollments if target_session and e['session_id'] == str(target_session.id)]
        if target_session else []
    )

    suggested_standard = suggest_next_standard(current_adm.standard if current_adm else '')
    branches = Branch.objects.filter(is_active=True).order_by('name')
    target_branch = current_adm.branch if current_adm else (branches.first() if branches else None)

    # Clean short roll number: branchcode-rollnumber (e.g. VAI-1)
    if current_adm and current_adm.roll_number and not current_adm.roll_number.startswith('SC-') and not current_adm.roll_number.endswith('-N'):
        if target_session and not StudentAdmission.objects.filter(branch=target_branch, session=target_session, roll_number=current_adm.roll_number).exists():
            suggested_roll = current_adm.roll_number
        else:
            suggested_roll = generate_next_roll_number(target_branch, target_session)
    else:
        suggested_roll = generate_next_roll_number(target_branch, target_session)

    courses = Course.objects.filter(is_active=True).order_by('sort_order', 'name')
    standard_in_courses = courses.filter(name=suggested_standard).exists()
    matched_course = courses.filter(name=suggested_standard).first()
    suggested_fees = matched_course.default_fee if (matched_course and matched_course.default_fee) else (total_fees if total_fees > 0 else 30000.0)

    context = {
        'student': student,
        'current_admission': current_adm,
        'current_pending_due': current_pending_due,
        'current_tuition_pending': current_tuition_pending,
        'current_extra_pending': current_extra_pending,
        'current_prior_pending': current_prior_pending,
        'sessions': sessions,
        'target_session': target_session,
        'no_future_session': no_future_session,
        'is_already_promoted': is_already_promoted,
        'existing_enrollments_json': json.dumps(existing_enrollments),
        'existing_courses_in_target': existing_courses_in_target,
        'suggested_standard': suggested_standard,
        'suggested_roll': suggested_roll,
        'suggested_fees': suggested_fees,
        'courses': courses,
        'standard_in_courses': standard_in_courses,
        'branches': branches,
    }

    if request.headers.get('Accept') == 'application/json':
        return JsonResponse({
            'studentId': student.id,
            'fullName': student.full_name,
            'studentCode': student.student_code,
            'currentStandard': current_adm.standard if current_adm else '',
            'currentRollNumber': current_adm.roll_number if current_adm else '',
            'currentPendingDue': float(current_pending_due),
            'suggestedStandard': suggested_standard,
            'suggestedRoll': suggested_roll,
            'suggestedFees': suggested_fees,
            'isAlreadyPromoted': is_already_promoted,
        })

    return render(request, 'modals/promote_student_modal.html', context)


def promote_student_view(request, student_id):
    """
    Executes student promotion to next academic session.
    Matches React POST /students/:id/promote.
    """
    student = get_object_or_404(Student, id=student_id)

    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_promote_students'):
        messages.error(request, "Access Denied: You do not have permission to promote students.")
        return redirect('student_detail', student_id=student.id)

    if not is_user_authorized_for_student(current_user, student):
        messages.error(request, "Access Denied: You cannot promote students outside your assigned branch.")
        return redirect('students_list')

    if request.method != 'POST':
        return redirect('student_detail', student_id=student.id)

    target_session_id = request.POST.get('target_session_id')
    target_branch_id = request.POST.get('target_branch_id')

    # If restricted branch manager, enforce assigned branch
    if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
        target_branch_id = str(current_user.branch_id)

    target_standard = request.POST.get('target_standard', '').strip()[:150]
    new_roll_number = request.POST.get('new_roll_number', '').strip()[:50]
    try:
        new_total_fees = parse_non_negative_money(request.POST.get('new_total_fees', 0.0))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('student_detail', student_id=student.id)
    carry_forward_due = request.POST.get('carry_forward_due') in ('true', 'on', True)
    due_notes = request.POST.get('due_notes', '').strip()

    prev_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.order_by('-created_at').first()
    branch_id = target_branch_id or (prev_adm.branch_id if prev_adm else None)

    target_branch_obj = Branch.objects.filter(id=branch_id).first() if branch_id else None
    target_session = AcademicSession.objects.filter(id=target_session_id, isActive=True).first() if target_session_id else None

    auto_roll = not new_roll_number
    # Auto-generate short sequential roll number if not provided (e.g. VAI-1)
    if auto_roll and target_branch_obj and target_session:
        new_roll_number = generate_next_roll_number(target_branch_obj, target_session)

    # Validation
    error_msg = None
    if not target_session_id or not target_standard or not new_roll_number or not target_branch_obj:
        error_msg = 'Target academic session, target branch, promoted class, and new roll number are required.'

    if not target_session:
        error_msg = 'Selected target academic session not found.'

    def _render_promote_error(msg):
        if request.headers.get('HX-Request'):
            sessions = list(AcademicSession.objects.filter(isActive=True).order_by('-start_date'))
            courses = Course.objects.filter(is_active=True).order_by('sort_order', 'name')
            branches = Branch.objects.filter(is_active=True).order_by('name')
            _, current_tuition_pending, current_extra_pending, current_prior_pending, current_pending_due = _compute_promotion_pending_dues(student, prev_adm)
            context = {
                'student': student,
                'current_admission': prev_adm,
                'current_pending_due': current_pending_due,
                'current_tuition_pending': current_tuition_pending,
                'current_extra_pending': current_extra_pending,
                'current_prior_pending': current_prior_pending,
                'sessions': sessions,
                'target_session': target_session,
                'is_already_promoted': False,
                'suggested_standard': target_standard,
                'suggested_roll': new_roll_number,
                'suggested_fees': new_total_fees,
                'courses': courses,
                'standard_in_courses': True,
                'branches': branches,
                'form_error': msg,
            }
            return render(request, 'modals/promote_student_modal.html', context)
        messages.error(request, msg)
        return redirect('student_detail', student_id=student.id)

    if error_msg:
        return _render_promote_error(error_msg)

    # Atomic promotion with student & branch row lock preventing concurrent duplicates
    same_course_warning = None
    try:
        with transaction.atomic():
            Student.objects.select_for_update().get(id=student.id)
            Branch.objects.select_for_update().filter(id=branch_id).first()

            if student.admissions.filter(session_id=target_session_id, standard__iexact=target_standard).exists():
                same_course_warning = (
                    f"Warning: {student.full_name} was already enrolled in '{target_standard}' "
                    f"for session {target_session.name}. An additional enrollment has been created."
                )

            if auto_roll:
                new_roll_number = generate_next_roll_number(target_branch_obj, target_session)
            elif StudentAdmission.objects.filter(branch_id=branch_id, session_id=target_session_id, roll_number=new_roll_number).exists():
                raise _ValidationAbort(f"Roll number '{new_roll_number}' is already in use in target branch and session.")

            previous_due_recorded = MONEY_ZERO

            # 1. Create new StudentAdmission in target session
            new_admission = StudentAdmission.objects.create(
                student=student,
                branch_id=branch_id,
                session=target_session,
                roll_number=new_roll_number,
                standard=target_standard,
                admission_date=timezone.now(),
                is_active=True,
            )

            # 2. Create fresh FeePlan for target session
            new_fee_plan = FeePlan.objects.create(
                admission=new_admission,
                session=target_session,
                total_fees=new_total_fees,
                total_discount=MONEY_ZERO,
                net_payable=new_total_fees,
            )

            # 3. Create flexible open installment
            Installment.objects.create(
                fee_plan=new_fee_plan,
                installment_no=1,
                label='Session Fee',
                due_date=timezone.now(),
                amount_due=new_total_fees,
            )
    except _ValidationAbort as vexc:
        return _render_promote_error(str(vexc))
    except IntegrityError:
        return _render_promote_error("Concurrent enrollment or roll number conflict occurred. Please try again.")

    invalidate_financial_cache()
    invalidate_student_cache()

    if request.headers.get('HX-Request'):
        _, current_tuition_pending, current_extra_pending, current_prior_pending, current_pending_due = _compute_promotion_pending_dues(student, prev_adm)
        context = {
            'success': True,
            'student': student,
            'current_admission': prev_adm,
            'current_pending_due': current_pending_due,
            'current_tuition_pending': current_tuition_pending,
            'current_extra_pending': current_extra_pending,
            'current_prior_pending': current_prior_pending,
            'new_admission': new_admission,
            'previous_due_recorded': previous_due_recorded,
            'same_course_warning': same_course_warning,
        }
        return render(request, 'modals/promote_student_modal.html', context)

    messages.success(
        request,
        f"Successfully promoted {student.full_name} to {new_admission.standard} for session {target_session.name}!"
    )
    if same_course_warning:
        messages.warning(request, same_course_warning)
    return redirect('student_detail', student_id=student.id)


def edit_admission_modal_view(request, student_id, admission_id):
    """
    Renders the Edit Enrollment & Fee Structure modal dialog via HTMX / AJAX.
    Allows updating:
    - Academic Session
    - Campus Branch
    - Class / Standard
    - Roll Number (with collision safety)
    - Admission Date
    - Total Agreed Tuition Fees (with installment rebalancing)
    - Primary Installment Due Date
    - Active / Archive status
    - Permanent deletion of this enrollment record
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_edit_students'):
        return HttpResponse('<div class="p-4 text-destructive text-sm font-semibold">Access Denied: You do not have permission to edit student enrollment.</div>', status=403)

    student = get_object_or_404(Student, id=student_id)
    admission = get_object_or_404(StudentAdmission, id=admission_id, student=student)

    if not is_user_authorized_for_student(current_user, student):
        return HttpResponse('<div class="p-4 text-destructive text-sm font-semibold">Access Denied: You cannot edit enrollment records outside your assigned branch.</div>', status=403)

    fee_plan = getattr(admission, 'fee_plan', None)
    valid_payments = admission.payments.filter(is_reversed=False)
    already_paid = sum((p.tuition_amount for p in valid_payments), MONEY_ZERO)
    payments_count = valid_payments.count()

    tot_fees = fee_plan.total_fees if fee_plan else MONEY_ZERO
    net_payable = fee_plan.net_payable if fee_plan else tot_fees
    pending_amount = max(MONEY_ZERO, net_payable - already_paid)

    installments = list(fee_plan.installments.order_by('installment_no')) if fee_plan else []
    primary_inst = next((i for i in installments if i.pending_amount > 0), installments[0] if installments else None)

    inst_due_date_str = ''
    if primary_inst and primary_inst.due_date:
        d = timezone.localtime(primary_inst.due_date) if timezone.is_aware(primary_inst.due_date) else primary_inst.due_date
        inst_due_date_str = d.strftime('%Y-%m-%d')

    adm_date_str = ''
    if admission.admission_date:
        d = timezone.localtime(admission.admission_date) if timezone.is_aware(admission.admission_date) else admission.admission_date
        adm_date_str = d.strftime('%Y-%m-%d')

    sessions = list(
        AcademicSession.objects.filter(
            Q(isActive=True) | Q(id=admission.session_id)
        ).distinct().order_by('-start_date')
    )
    if _is_branch_restricted(current_user):
        branches = list(Branch.objects.filter(id=current_user.branch_id).order_by('name')) if current_user.branch_id else []
    else:
        branches = list(
            Branch.objects.filter(
                Q(is_active=True) | Q(id=admission.branch_id)
            ).distinct().order_by('name')
        )
    courses = list(Course.objects.filter(is_active=True).order_by('sort_order', 'name'))
    standard_in_courses = any(c.name == admission.standard for c in courses)

    can_delete = has_permission(current_user, 'can_delete_students')
    total_enrollments_count = student.admissions.count()

    context = {
        'student': student,
        'admission': admission,
        'fee_plan': fee_plan,
        'already_paid': already_paid,
        'payments_count': payments_count,
        'extra_charges_count': admission.extra_charges.count(),
        'pending_amount': pending_amount,
        'inst_due_date_str': inst_due_date_str,
        'adm_date_str': adm_date_str,
        'sessions': sessions,
        'branches': branches,
        'courses': courses,
        'standard_in_courses': standard_in_courses,
        'can_delete': can_delete,
        'total_enrollments_count': total_enrollments_count,
    }
    return render(request, 'modals/edit_admission_modal.html', context)


@require_POST
def update_admission_view(request, student_id, admission_id):
    """
    Processes updates, archive toggle, or permanent deletion for a specific StudentAdmission.
    """
    student = get_object_or_404(Student, id=student_id)
    admission = get_object_or_404(StudentAdmission, id=admission_id, student=student)

    current_user = _resolve_current_user(request)

    if not has_permission(current_user, 'can_edit_students'):
        messages.error(request, "Access Denied: You do not have permission to modify student enrollments.")
        return redirect('student_detail', student_id=student.id)

    if not is_user_authorized_for_branch(current_user, admission.branch_id):
        messages.error(request, "Access Denied: You cannot modify enrollment records outside your assigned branch.")
        return redirect('students_list')

    action = request.POST.get('action', 'update_enrollment')

    # 1. ACTION: Permanent Delete Enrollment
    if action == 'delete_enrollment':
        if not has_permission(current_user, 'can_delete_students'):
            messages.error(request, "Access Denied: You do not have permission to delete student enrollments.")
            return redirect(f"/students/{student.id}/?admission_id={admission.id}")

        confirm_delete = request.POST.get('confirm_delete')
        if confirm_delete != 'true':
            messages.error(request, "Deletion aborted: Explicit confirmation is required to delete this enrollment.")
            target_url = f"/students/{student.id}/?admission_id={admission.id}"
            if request.headers.get('HX-Request'):
                response = HttpResponse(status=204)
                response['HX-Redirect'] = target_url
                return response
            return redirect(target_url)

        sess_name = admission.session.name if admission.session else 'Session'
        std_name = admission.standard or 'Course'

        active_payments = admission.payments.filter(is_reversed=False)
        if active_payments.exists():
            tot_p = sum((p.total_amount for p in active_payments), MONEY_ZERO)
            messages.error(
                request,
                f"Financial Protection Guard: Cannot permanently delete enrollment '{sess_name}' ({std_name}) "
                f"because {active_payments.count()} active payment receipt(s) totaling ₹{tot_p:,.0f} are attached to it. "
                "In compliance with accounting standards, receipts cannot be deleted. Please refund/void the receipts first or mark this enrollment as Inactive/Archived."
            )
            target_url = f"/students/{student.id}/?admission_id={admission.id}"
            if request.headers.get('HX-Request'):
                response = HttpResponse(status=204)
                response['HX-Redirect'] = target_url
                return response
            return redirect(target_url)

        linked_extra_charges = admission.extra_charges.all()
        if linked_extra_charges.exists():
            tot_ec = sum((ch.amount or MONEY_ZERO for ch in linked_extra_charges), MONEY_ZERO)
            messages.error(
                request,
                f"Financial Protection Guard: Cannot permanently delete enrollment '{sess_name}' ({std_name}) "
                f"because {linked_extra_charges.count()} Extra Charge(s) totaling ₹{tot_ec:,.0f} are linked to it. "
                "Please delete or reassign those extra charges to another session/General account first."
            )
            target_url = f"/students/{student.id}/?admission_id={admission.id}"
            if request.headers.get('HX-Request'):
                response = HttpResponse(status=204)
                response['HX-Redirect'] = target_url
                return response
            return redirect(target_url)

        with transaction.atomic():
            if hasattr(admission, 'fee_plan') and admission.fee_plan:
                fp = admission.fee_plan
                for inst in fp.installments.all():
                    inst.allocations.all().delete()
                fp.installments.all().delete()
                fp.discounts.all().delete()
                fp.delete()

            # Clean up payments directly attached to this admission
            admission.payments.all().delete()
            admission.delete()

        invalidate_financial_cache()
        invalidate_student_cache(student.id)

        messages.success(request, f"Enrollment for '{sess_name}' ({std_name}) has been permanently deleted.")
        remaining_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.first()
        target_url = f"/students/{student.id}/?admission_id={remaining_adm.id}" if remaining_adm else f"/students/{student.id}/"
        if request.headers.get('HX-Request'):
            response = HttpResponse(status=204)
            response['HX-Redirect'] = target_url
            return response
        return redirect(target_url)

    # 2. ACTION: Toggle Archive / Reactivate
    elif action == 'toggle_archive':
        admission.is_active = not admission.is_active
        admission.save(update_fields=['is_active'])
        invalidate_financial_cache()
        invalidate_student_cache(student.id)
        word = "reactivated" if admission.is_active else "archived"
        messages.success(request, f"Enrollment for '{admission.session.name}' has been {word}.")
        target_url = f"/students/{student.id}/?admission_id={admission.id}"
        if request.headers.get('HX-Request'):
            response = HttpResponse(status=204)
            response['HX-Redirect'] = target_url
            return response
        return redirect(target_url)

    # 3. ACTION: Update Enrollment & Fee Plan
    elif action == 'update_enrollment':
        target_session_id = request.POST.get('session_id')
        target_branch_id = request.POST.get('branch_id')
        if current_user and current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
            target_branch_id = str(current_user.branch_id) if current_user.branch_id else None
        standard = request.POST.get('standard', '').strip()[:150]
        roll_number = request.POST.get('roll_number', '').strip()[:50]
        admission_date_str = request.POST.get('admission_date', '').strip()
        total_fees_str = request.POST.get('total_fees', '').strip()
        installment_due_date_str = request.POST.get('installment_due_date', '').strip()
        is_active = request.POST.get('is_active') in ('true', '1', 'on')

        fee_plan = getattr(admission, 'fee_plan', None)
        valid_payments = admission.payments.filter(is_reversed=False)
        already_paid = sum((p.tuition_amount for p in valid_payments), MONEY_ZERO)
        payments_count = valid_payments.count()

        form_error = None
        new_total_fees = MONEY_ZERO

        if not target_session_id or not target_branch_id or not standard or not roll_number:
            form_error = "Session, Branch, Course / Standard, and Roll Number are required."

        if not form_error:
            try:
                new_total_fees = parse_non_negative_money(total_fees_str, allow_blank=False)
            except ValueError as exc:
                form_error = str(exc)

        if not form_error and new_total_fees < already_paid:
            form_error = (
                f"Total Agreed Fees (₹{new_total_fees:,.0f}) "
                f"cannot be less than already collected payments (₹{already_paid:,.0f})."
            )

        target_session = AcademicSession.objects.filter(id=target_session_id).first() if not form_error else None
        target_branch = Branch.objects.filter(id=target_branch_id).first() if not form_error else None

        if not form_error and not target_session:
            form_error = "Selected academic session not found."
        if not form_error and not target_branch:
            form_error = "Selected campus branch not found."

        # Check roll number collision (multiple courses per session are allowed with distinct roll numbers)
        if not form_error:
            collision = StudentAdmission.objects.filter(
                branch=target_branch,
                session=target_session,
                roll_number=roll_number
            ).exclude(id=admission.id).exists()
            if collision:
                form_error = f"Roll number '{roll_number}' is already taken in {target_branch.name} for {target_session.name}."

        parsed_adm_date = None
        if not form_error and admission_date_str:
            try:
                parsed_adm_date = parse_form_date(admission_date_str)
            except ValueError as exc:
                form_error = str(exc)

        parsed_due_date = None
        if not form_error and installment_due_date_str:
            try:
                parsed_due_date = parse_form_date(installment_due_date_str)
            except ValueError as exc:
                form_error = str(exc)

        def _render_edit_adm_error(err_txt):
            if request.headers.get('HX-Request'):
                sessions = list(
                    AcademicSession.objects.filter(
                        Q(isActive=True) | Q(id=admission.session_id)
                    ).distinct().order_by('-start_date')
                )
                if _is_branch_restricted(current_user):
                    branches = list(Branch.objects.filter(id=current_user.branch_id).order_by('name')) if current_user.branch_id else []
                else:
                    branches = list(
                        Branch.objects.filter(
                            Q(is_active=True) | Q(id=admission.branch_id)
                        ).distinct().order_by('name')
                    )
                courses = list(Course.objects.filter(is_active=True).order_by('sort_order', 'name'))
                context = {
                    'student': student,
                    'admission': admission,
                    'fee_plan': fee_plan,
                    'already_paid': already_paid,
                    'payments_count': payments_count,
                    'extra_charges_count': admission.extra_charges.count(),
                    'pending_amount': max(MONEY_ZERO, (fee_plan.net_payable if fee_plan else MONEY_ZERO) - already_paid),
                    'inst_due_date_str': installment_due_date_str,
                    'adm_date_str': admission_date_str,
                    'sessions': sessions,
                    'branches': branches,
                    'courses': courses,
                    'standard_in_courses': any(c.name == admission.standard for c in courses),
                    'can_delete': has_permission(current_user, 'can_delete_students'),
                    'total_enrollments_count': student.admissions.count(),
                    'form_error': err_txt,
                }
                return render(request, 'modals/edit_admission_modal.html', context)
            messages.error(request, err_txt)
            return redirect(f"/students/{student.id}/?admission_id={admission.id}")

        if form_error:
            return _render_edit_adm_error(form_error)

        try:
            with transaction.atomic():
                admission = StudentAdmission.objects.select_for_update().get(id=admission.id)
                locked_valid_payments = admission.payments.filter(is_reversed=False)
                locked_paid = sum((p.tuition_amount for p in locked_valid_payments), MONEY_ZERO)
                if new_total_fees < locked_paid:
                    raise _ValidationAbort(
                        f"Total Agreed Fees (₹{new_total_fees:,.0f}) cannot be less than already collected payments (₹{locked_paid:,.0f})."
                    )
                if StudentAdmission.objects.filter(branch=target_branch, session=target_session, roll_number=roll_number).exclude(id=admission.id).exists():
                    raise _ValidationAbort(f"Roll number '{roll_number}' is already taken in {target_branch.name} for session {target_session.name}.")

                admission.session = target_session
                admission.branch = target_branch
                admission.standard = standard
                admission.roll_number = roll_number
                if parsed_adm_date:
                    admission.admission_date = parsed_adm_date
                admission.is_active = is_active
                admission.save()

                # Synchronize payments & extra charges branch and session for consistency
                admission.payments.all().update(branch=target_branch, session=target_session)
                admission.extra_charges.all().update(branch=target_branch, session=target_session)

                # Update FeePlan (locked)
                locked_fp = FeePlan.objects.select_for_update().filter(admission=admission).first()
                actual_disc = locked_fp.discounts.aggregate(tot=Sum('amount'))['tot'] or MONEY_ZERO if locked_fp else MONEY_ZERO
                if not locked_fp:
                    fee_plan = FeePlan.objects.create(
                        admission=admission,
                        session=target_session,
                        total_fees=new_total_fees + actual_disc,
                        total_discount=actual_disc,
                        net_payable=new_total_fees,
                    )
                else:
                    locked_fp.session = target_session
                    locked_fp.total_discount = actual_disc
                    locked_fp.total_fees = new_total_fees + actual_disc
                    locked_fp.net_payable = new_total_fees
                    locked_fp.save()
                    fee_plan = locked_fp

                # Synchronize Installments
                installments = list(fee_plan.installments.select_for_update().order_by('installment_no'))
                if not installments:
                    Installment.objects.create(
                        fee_plan=fee_plan,
                        installment_no=1,
                        label='Session Fee',
                        due_date=parsed_due_date or timezone.now(),
                        amount_due=fee_plan.net_payable
                    )
                elif len(installments) == 1:
                    inst = installments[0]
                    inst.amount_due = fee_plan.net_payable
                    if parsed_due_date:
                        inst.due_date = parsed_due_date
                    inst.save()
                else:
                    remaining_target = fee_plan.net_payable
                    for idx, inst in enumerate(installments):
                        alloc_paid = sum((a.allocated_amount for a in inst.allocations.filter(payment__is_reversed=False)), MONEY_ZERO)
                        if idx == len(installments) - 1:
                            inst.amount_due = max(alloc_paid, max(MONEY_ZERO, remaining_target))
                            if parsed_due_date:
                                inst.due_date = parsed_due_date
                            inst.save()
                        else:
                            inst_target = max(alloc_paid, min(inst.amount_due, remaining_target))
                            inst.amount_due = inst_target
                            inst.save()
                            remaining_target -= inst_target
        except _ValidationAbort as vexc:
            return _render_edit_adm_error(str(vexc))
        except IntegrityError:
            return _render_edit_adm_error("Enrollment conflict occurred (duplicate session or roll number in branch).")

        invalidate_financial_cache()
        invalidate_student_cache(student.id)

        if request.headers.get('HX-Request'):
            context = {
                'success': True,
                'student': student,
                'admission': admission,
                'fee_plan': fee_plan,
            }
            return render(request, 'modals/edit_admission_modal.html', context)

        messages.success(request, f"Enrollment & Fee Structure for {admission.session.name} ({admission.standard}) updated successfully!")
        return redirect(f"/students/{student.id}/?admission_id={admission.id}")


def batch_promote_modal_view(request):
    """
    Renders batch promotion modal with live selection preview and aggregate dues.
    Matches React BatchPromoteModal.tsx.
    """
    current_user = _resolve_current_user(request)
    if not has_permission(current_user, 'can_promote_students'):
        return HttpResponse('<div class="p-6 text-rose-600 font-bold text-center">Access Denied: You do not have permission to batch promote students.</div>', status=403)

    raw_student_ids = request.POST.getlist('student_ids') or request.GET.getlist('student_ids')
    if not raw_student_ids:
        raw_ids = request.POST.get('student_ids', '') or request.GET.get('student_ids', '')
        if raw_ids:
            raw_student_ids = [s.strip() for s in raw_ids.split(',') if s.strip()]
    student_ids = list(dict.fromkeys(str(s).strip() for s in raw_student_ids if str(s).strip()))

    selected_students = []
    total_dues_across_selected = MONEY_ZERO

    for s_id in student_ids:
        st = Student.objects.filter(id=s_id).first()
        if not st or not is_user_authorized_for_student(current_user, st):
            continue
        adm = st.admissions.filter(is_active=True).order_by('-created_at').first() or st.admissions.order_by('-created_at').first()
        _, tuition_pend, extra_pend, prior_pend, pending = _compute_promotion_pending_dues(st, adm)
        total_dues_across_selected += pending
        enrolled_session_set = {str(sid) for sid in st.admissions.values_list('session_id', flat=True)}
        enrollments_list = [
            {'session_id': str(a.session_id), 'standard': a.standard or ''}
            for a in st.admissions.all()
        ]

        selected_students.append({
            'id': st.id,
            'full_name': st.full_name,
            'roll_number': adm.roll_number if adm else '—',
            'standard': adm.standard if adm else '—',
            'branch_name': adm.branch.name if adm and adm.branch else '',
            'pending_fees': pending,
            'enrolled_session_set': enrolled_session_set,
            'enrolled_session_ids': ','.join(sorted(enrolled_session_set)),
            'enrollments_json': json.dumps(enrollments_list),
        })

    sessions = list(AcademicSession.objects.filter(isActive=True).order_by('-start_date'))
    non_current_sessions = [s for s in sessions if not s.is_current]
    ordered_candidates = non_current_sessions + [s for s in sessions if s.is_current]
    target_session = next(
        (s for s in ordered_candidates if any(str(s.id) not in st_info['enrolled_session_set'] for st_info in selected_students)),
        ordered_candidates[0] if ordered_candidates else None,
    )
    all_sessions_fully_enrolled = bool(selected_students) and bool(sessions) and all(
        all(str(s.id) in st_info['enrolled_session_set'] for st_info in selected_students)
        for s in sessions
    )
    branches = Branch.objects.filter(is_active=True).order_by('name')
    if current_user and current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        branches = branches.filter(id=current_user.branch_id) if current_user.branch_id else Branch.objects.none()
    courses = Course.objects.filter(is_active=True).order_by('sort_order', 'name')
    default_fees = courses.first().default_fee if courses.first() and courses.first().default_fee else 30000.0

    context = {
        'selected_students': selected_students,
        'total_dues_across_selected': total_dues_across_selected,
        'sessions': sessions,
        'target_session': target_session,
        'all_sessions_fully_enrolled': all_sessions_fully_enrolled,
        'branches': branches,
        'courses': courses,
        'default_fees': default_fees,
    }
    return render(request, 'modals/batch_promote_modal.html', context)


def batch_promote_view(request):
    """
    Executes batch promotion for selected students.
    Matches React POST /students/batch-promote.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_promote_students'):
        messages.error(request, "Access Denied: You do not have permission to batch promote students.")
        return redirect('students_list')

    if request.method != 'POST':
        return redirect('students_list')

    raw_student_ids = request.POST.getlist('student_ids')
    student_ids = list(dict.fromkeys(str(s).strip() for s in raw_student_ids if str(s).strip()))
    target_session_id = request.POST.get('target_session_id')
    target_branch_id = request.POST.get('target_branch_id')
    target_standard = request.POST.get('target_standard', '').strip()
    try:
        default_total_fees = parse_non_negative_money(request.POST.get('default_total_fees', 0.0))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('students_list')
    carry_forward_dues = request.POST.get('carry_forward_dues') in ('true', 'on', True)

    target_session = AcademicSession.objects.filter(id=target_session_id, isActive=True).first() if target_session_id else None

    if not student_ids or not target_session or not target_standard:
        if request.headers.get('HX-Request'):
            return render(request, 'modals/batch_promote_modal.html', {
                'form_error': 'Student selection, target session, and target standard are required.',
                'sessions': AcademicSession.objects.filter(isActive=True).order_by('-start_date'),
                'branches': Branch.objects.filter(is_active=True).order_by('name'),
                'courses': Course.objects.filter(is_active=True).order_by('sort_order', 'name'),
            })
        messages.error(request, 'Target academic session and standard class are required.')
        return redirect('students_list')

    promoted_count = 0
    skipped_list = []
    same_course_warnings = []

    for s_id in student_ids:
        student = Student.objects.filter(id=s_id).first()
        if not student:
            skipped_list.append({'name': s_id, 'reason': 'Student record not found'})
            continue

        if not is_user_authorized_for_student(current_user, student):
            skipped_list.append({'name': student.full_name, 'reason': 'Access denied outside assigned branch'})
            continue

        prev_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.order_by('-created_at').first()
        if not prev_adm:
            skipped_list.append({'name': student.full_name, 'reason': 'No prior admission record found'})
            continue

        if current_user and current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
            branch_id = str(current_user.branch_id) if current_user.branch_id else None
        else:
            branch_id = prev_adm.branch_id if (not target_branch_id or target_branch_id == 'KEEP') else target_branch_id

        if not branch_id:
            skipped_list.append({'name': student.full_name, 'reason': 'No valid target branch available'})
            continue

        target_branch = Branch.objects.filter(id=branch_id).first()
        base_roll = prev_adm.roll_number if prev_adm else None

        try:
            with transaction.atomic():
                Student.objects.select_for_update().get(id=student.id)
                if target_branch:
                    Branch.objects.select_for_update().get(id=target_branch.id)

                had_same_course = student.admissions.filter(
                    session=target_session,
                    standard__iexact=target_standard,
                ).exists()

                if base_roll and not base_roll.startswith('SC-') and not base_roll.endswith('-N') and not StudentAdmission.objects.filter(branch_id=branch_id, session=target_session, roll_number=base_roll).exists():
                    new_roll = base_roll[:50]
                else:
                    new_roll = generate_next_roll_number(target_branch, target_session)[:50]

                new_adm = StudentAdmission.objects.create(
                    student=student,
                    branch_id=branch_id,
                    session=target_session,
                    roll_number=new_roll,
                    standard=target_standard[:150],
                    admission_date=timezone.now(),
                    is_active=True,
                )

                new_plan = FeePlan.objects.create(
                    admission=new_adm,
                    session=target_session,
                    total_fees=default_total_fees,
                    total_discount=MONEY_ZERO,
                    net_payable=default_total_fees,
                )

                Installment.objects.create(
                    fee_plan=new_plan,
                    installment_no=1,
                    label='Session Fee',
                    due_date=timezone.now(),
                    amount_due=default_total_fees,
                )

                if had_same_course:
                    same_course_warnings.append({
                        'name': student.full_name,
                        'standard': target_standard,
                        'roll_number': new_roll,
                    })
        except _ValidationAbort as vexc:
            skipped_list.append({'name': student.full_name, 'reason': str(vexc)})
            continue
        except IntegrityError:
            skipped_list.append({'name': student.full_name, 'reason': 'Concurrent roll number or enrollment conflict'})
            continue

        promoted_count += 1

    if promoted_count > 0:
        invalidate_financial_cache()
        invalidate_student_cache()

    result_summary = {
        'promoted_count': promoted_count,
        'skipped_count': len(skipped_list),
        'skipped_list': skipped_list,
        'same_course_warnings': same_course_warnings,
        'same_course_warning_count': len(same_course_warnings),
        'total_requested': len(student_ids),
        'target_standard': target_standard,
        'session_name': target_session.name,
    }

    if request.headers.get('HX-Request'):
        return render(request, 'modals/batch_promote_modal.html', {'result_summary': result_summary})

    messages.success(request, f"Successfully promoted {promoted_count} students to {target_standard} ({target_session.name})!")
    return redirect('students_list')


def courses_list_view(request):
    """
    Standard Classes & Courses Management matching CoursesPage.tsx.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_manage_courses'):
        messages.error(request, "Access Denied: You do not have permission to manage classes and courses.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'create':
            name = request.POST.get('name', '').strip()[:150]
            code = (request.POST.get('code', '').strip().upper()[:50]) or None
            description = request.POST.get('description', '').strip() or None
            default_fee_str = request.POST.get('default_fee', '').strip()
            sort_order_str = request.POST.get('sort_order', '0').strip()
            is_active = request.POST.get('is_active') == 'on'

            if not name:
                messages.error(request, "Class / Course name is required.")
                return redirect('courses_list')

            try:
                default_fee = parse_non_negative_money(default_fee_str, default=None)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('courses_list')
            try:
                sort_order = int(sort_order_str)
            except ValueError:
                sort_order = 0

            try:
                with transaction.atomic():
                    if Course.objects.filter(name__iexact=name).exists():
                        raise _ValidationAbort(f"Course '{name}' already exists.")
                    course = Course.objects.create(
                        name=name,
                        code=code,
                        description=description,
                        default_fee=default_fee,
                        sort_order=sort_order,
                        is_active=is_active,
                    )
            except _ValidationAbort as vexc:
                messages.error(request, str(vexc))
                return redirect('courses_list')
            except IntegrityError:
                messages.error(request, f"Course '{name}' already exists.")
                return redirect('courses_list')
            messages.success(request, f"Course '{course.name}' created successfully.")
            return redirect('courses_list')

        elif action == 'update':
            course_id = request.POST.get('course_id')
            course = get_object_or_404(Course, id=course_id)
            name = request.POST.get('name', '').strip()[:150]
            code = (request.POST.get('code', '').strip().upper()[:50]) or None
            description = request.POST.get('description', '').strip() or None
            default_fee_str = request.POST.get('default_fee', '').strip()
            sort_order_str = request.POST.get('sort_order', '0').strip()
            is_active = request.POST.get('is_active') == 'on'

            if not name:
                messages.error(request, "Class / Course name is required.")
                return redirect('courses_list')

            try:
                new_default_fee = parse_non_negative_money(default_fee_str, default=None)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('courses_list')
            try:
                new_sort = int(sort_order_str)
            except ValueError:
                new_sort = course.sort_order

            try:
                with transaction.atomic():
                    course = Course.objects.select_for_update().get(id=course.id)
                    if name.lower() != course.name.lower() and Course.objects.filter(name__iexact=name).exclude(id=course.id).exists():
                        raise _ValidationAbort(f"Course '{name}' already exists.")
                    old_name = course.name
                    if name != old_name:
                        StudentAdmission.objects.filter(standard=old_name).update(standard=name)
                    course.name = name
                    course.code = code
                    course.description = description
                    course.default_fee = new_default_fee
                    course.sort_order = new_sort
                    course.is_active = is_active
                    course.save()
            except _ValidationAbort as vexc:
                messages.error(request, str(vexc))
                return redirect('courses_list')
            except IntegrityError:
                messages.error(request, f"Course '{name}' already exists.")
                return redirect('courses_list')
            messages.success(request, f"Course '{course.name}' updated successfully.")
            return redirect('courses_list')

        elif action == 'toggle_status':
            course_id = request.POST.get('course_id')
            course = get_object_or_404(Course, id=course_id)
            course.is_active = not course.is_active
            course.save()
            status_text = "Active" if course.is_active else "Inactive"
            messages.success(request, f"Course '{course.name}' status set to {status_text}.")
            return redirect('courses_list')

        elif action == 'delete':
            course_id = request.POST.get('course_id')
            course = get_object_or_404(Course, id=course_id)
            enrolled_count = StudentAdmission.objects.filter(standard=course.name).count()
            if enrolled_count > 0:
                messages.error(request, f"Cannot delete course '{course.name}' because {enrolled_count} student admission(s) are currently enrolled. Deactivate it instead.")
            else:
                name = course.name
                course.delete()
                messages.success(request, f"Course '{name}' deleted successfully.")
            return redirect('courses_list')

    # GET
    search_q = request.GET.get('q', '').strip()
    courses_qs = Course.objects.all().order_by('sort_order', 'name')
    if search_q:
        courses_qs = courses_qs.filter(
            Q(name__icontains=search_q) |
            Q(code__icontains=search_q) |
            Q(description__icontains=search_q)
        )

    all_courses = list(Course.objects.all())
    total_courses = len(all_courses)
    active_count = sum(1 for c in all_courses if c.is_active)
    inactive_count = total_courses - active_count

    # Aggregate student counts by standard in 1 single query
    std_counts = dict(
        StudentAdmission.objects.values('standard').annotate(cnt=Count('id')).values_list('standard', 'cnt')
    )

    courses_data = []
    for c in courses_qs:
        enrolled_count = std_counts.get(c.name, 0)
        courses_data.append({
            'course': c,
            'enrolled_count': enrolled_count,
        })

    overall_enrolled = sum(std_counts.values())

    context = {
        'courses_data': courses_data,
        'total_courses': total_courses,
        'active_count': active_count,
        'inactive_count': inactive_count,
        'total_enrolled': overall_enrolled,
        'search_q': search_q,
    }
    return render(request, 'courses.html', context)

# -------------------------------------------------------------
# Fee Accounting, Collection & Receipt Architecture (Step 9)
# -------------------------------------------------------------

def number_to_words_inr(amount: float) -> str:
    """
    Converts numeric amount to official Indian Rupee Words matching React numberToWordsINR.
    """
    num = int(amount)
    if num == 0:
        return 'Rupees Zero Only'

    a = [
        '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
        'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
        'Seventeen', 'Eighteen', 'Nineteen'
    ]
    b = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']

    if len(str(num)) > 9:
        return f"Rupees {num:,} Only"

    def in_words(n: int) -> str:
        s = ''
        if n >= 10000000:
            s += f"{in_words(n // 10000000)} Crore "
            n %= 10000000
        if n >= 100000:
            s += f"{in_words(n // 100000)} Lakh "
            n %= 100000
        if n >= 1000:
            s += f"{in_words(n // 1000)} Thousand "
            n %= 1000
        if n >= 100:
            s += f"{in_words(n // 100)} Hundred "
            n %= 100
        if n > 0:
            if s != '':
                s += 'and '
            if n < 20:
                s += a[n]
            else:
                s += b[n // 10]
                if n % 10:
                    s += f" {a[n % 10]}"
        return s.strip()

    words = in_words(num)
    return f"Rupees {words} Only"


def extract_academic_year(session) -> str:
    """
    Extracts a clean academic year string in YYYY-YY format (e.g., '2026-27').
    Handles '2026-27', '2026-2027', '2026-27_TEST_STEP14_REPORTS', etc.
    """
    if session:
        # 1. Match from session.name
        name_str = str(getattr(session, 'name', '') or '').strip()
        m = re.search(r'(\d{4})[-/](\d{2,4})', name_str)
        if m:
            y1, y2 = m.group(1), m.group(2)
            if len(y2) == 4:
                y2 = y2[-2:]
            return f"{y1}-{y2}"

        # 2. Match from session.display_name
        disp_str = str(getattr(session, 'display_name', '') or '').strip()
        m = re.search(r'(\d{4})[-/](\d{2,4})', disp_str)
        if m:
            y1, y2 = m.group(1), m.group(2)
            if len(y2) == 4:
                y2 = y2[-2:]
            return f"{y1}-{y2}"

        # 3. Match from session.start_date
        s_date = getattr(session, 'start_date', None)
        if s_date:
            try:
                y = s_date.year
                return f"{y}-{str(y + 1)[-2:]}"
            except Exception:
                pass

    now = timezone.now()
    y = now.year
    return f"{y}-{str(y + 1)[-2:]}"


_receipt_counter_lock = threading.Lock()


def generate_sequential_receipt_number(branch, session) -> str:
    """
    Thread-safe atomic sequential receipt number generator.
    Guarded with threading.Lock() to guarantee zero race collisions under Waitress multi-threaded WSGI.
    Format: academicyear-branchcode-receipt number
    Example: 2026-27-VAI-REC1
    """
    with _receipt_counter_lock:
        if not branch:
            branch = Branch.objects.filter(is_active=True).first() or Branch.objects.first()
        if not session:
            session = (
                AcademicSession.objects.filter(is_current=True, isActive=True).first()
                or AcademicSession.objects.filter(isActive=True).first()
                or AcademicSession.objects.first()
            )

        academic_year = extract_academic_year(session)
        branch_code = extract_branch_code(branch)
        prefix = f"{academic_year}-{branch_code}-REC"

        if branch and session:
            with transaction.atomic():
                counter = ReceiptCounter.objects.select_for_update().filter(
                    branch=branch,
                    session=session,
                ).first()
                if counter is None:
                    try:
                        with transaction.atomic():
                            ReceiptCounter.objects.create(
                                branch=branch,
                                session=session,
                                prefix=prefix,
                                last_number=0,
                            )
                    except IntegrityError:
                        pass
                    counter = ReceiptCounter.objects.select_for_update().get(
                        branch=branch,
                        session=session,
                    )
                while True:
                    counter.last_number += 1
                    receipt_no = f"{prefix}{counter.last_number}"
                    if not Payment.objects.filter(receipt_number=receipt_no).exists():
                        break

                counter.prefix = prefix
                counter.save()
                return receipt_no
        else:
            # Fallback when no Branch/Session entity exists in database
            seq = Payment.objects.count() + 1
            while True:
                receipt_no = f"{prefix}{seq}"
                if not Payment.objects.filter(receipt_number=receipt_no).exists():
                    return receipt_no
                seq += 1


def fee_collect_view(request):
    """
    Fee Collection & Receipts Register matching CollectFeesPage.tsx.
    Supports:
    - Tab 1: Collection Entry Form (with auto FIFO installment allocation, overpayment guard, duplicate check, and next promise due date)
    - Tab 2: Payment Receipts History (with 4 KPI cards, filters, and printable receipt modals)
    - Reversal / Voiding of receipts with reasons and ledger rollbacks
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_collect_fees'):
        messages.error(request, "Access Denied: You do not have permission to access Fee Collection.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action')

        # 1. Reverse / Refund Payment
        if action == 'reverse_payment':
            if not has_permission(current_user, 'can_void_receipts'):
                messages.error(request, "Access Denied: You do not have permission to refund or void receipts.")
                return redirect(f"{request.path}?tab=history")
            payment_id = request.POST.get('payment_id')
            refund_mode = request.POST.get('refund_mode', 'CASH').strip().upper()
            reversal_reason = request.POST.get('reversal_reason', '').strip()

            payment = get_object_or_404(Payment, id=payment_id)
            if not is_user_authorized_for_branch(current_user, payment.branch_id):
                messages.error(request, "Access Denied: You cannot void receipts outside your assigned branch.")
                return redirect(f"{request.path}?tab=history")
            if refund_mode not in VALID_PAYMENT_MODES:
                refund_mode = 'CASH'

            try:
                payment = _reverse_payment_atomically(
                    payment.id,
                    current_user,
                    refund_mode,
                    reversal_reason,
                )
            except _ValidationAbort as vexc:
                messages.warning(request, str(vexc))
                return redirect(f"{request.path}?tab=history")

            messages.success(
                request,
                f"Receipt #{payment.receipt_number} of ₹{payment.total_amount:,.0f} has been refunded/returned via {refund_mode}. "
                f"Student pending dues have been increased by ₹{payment.total_amount:,.0f}."
            )
            return redirect(f"{request.path}?tab=history")

        # 2. Collect Payment
        elif action == 'collect_payment':
            student_id = request.POST.get('student_id')
            target_type = request.POST.get('target_type', 'ADMISSION')
            admission_id = request.POST.get('admission_id')
            previous_due_id = request.POST.get('previous_due_id')
            amount_str = request.POST.get('amount', '0').strip()
            payment_mode = request.POST.get('payment_mode', 'UPI').strip().upper()
            payment_date_str = request.POST.get('payment_date')
            reference_number = (request.POST.get('reference_number', '').strip()[:100]) or None
            notes = request.POST.get('notes', '').strip() or None
            next_due_date_str = request.POST.get('next_due_date', '').strip()
            allow_duplicate = request.POST.get('allow_duplicate') in ('true', 'on', True)

            if payment_mode not in VALID_PAYMENT_MODES:
                messages.error(request, "Invalid payment mode selected.")
                return redirect(f"{request.path}?tab=collect&student_id={student_id}")

            try:
                amount = parse_non_negative_money(amount_str, allow_blank=False)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect(f"{request.path}?tab=collect&student_id={student_id}")

            student = get_object_or_404(Student, id=student_id)
            if not is_user_authorized_for_student(current_user, student):
                messages.error(request, "Access Denied: You cannot collect fees for students outside your assigned branch.")
                return redirect(f"{request.path}?tab=collect")

            if amount <= 0:
                messages.error(request, "Please enter a valid positive payment amount.")
                return redirect(f"{request.path}?tab=collect&student_id={student.id}")

            # Parse payment date
            try:
                parsed_payment_date = parse_form_date(payment_date_str, default=timezone.now())
                # Combine user-selected date with current time so receipts
                # don't all show midnight (12:00 AM).
                if parsed_payment_date and payment_date_str:
                    now_local = timezone.localtime(timezone.now())
                    parsed_payment_date = parsed_payment_date.replace(
                        hour=now_local.hour,
                        minute=now_local.minute,
                        second=now_local.second,
                        microsecond=now_local.microsecond,
                    )
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect(f"{request.path}?tab=collect&student_id={student.id}")

            # Route A: Previous Session Due Payment (atomic with row lock)
            if target_type == 'PREVIOUS_DUE' and previous_due_id:
                _, scope_s_id, _, _ = get_active_scope(request)
                prev_due_lookup = {'id': previous_due_id, 'student': student}
                if scope_s_id and scope_s_id != 'ALL':
                    prev_due_lookup['current_session_id'] = scope_s_id
                get_object_or_404(PreviousSessionDue, **prev_due_lookup)

                if _is_branch_restricted(current_user):
                    active_adm = (
                        student.admissions.filter(branch_id=current_user.branch_id, is_active=True).order_by('-created_at').first()
                        or student.admissions.filter(branch_id=current_user.branch_id).order_by('-created_at').first()
                    )
                    target_branch = active_adm.branch if active_adm else (
                        Branch.objects.filter(id=current_user.branch_id, is_active=True).first()
                    )
                else:
                    active_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.first()
                    target_branch = active_adm.branch if active_adm else Branch.objects.filter(is_active=True).first()

                if not target_branch or not is_user_authorized_for_branch(current_user, target_branch.id):
                    messages.error(request, "Access Denied: You cannot collect prior dues outside your assigned branch.")
                    return redirect(f"{request.path}?tab=collect")

                try:
                    with transaction.atomic():
                        prev_due = PreviousSessionDue.objects.select_for_update().get(**prev_due_lookup)
                        due_remaining = max(MONEY_ZERO, prev_due.outstanding_amount - prev_due.collected_amount)

                        if not allow_duplicate:
                            five_mins_ago = timezone.now() - timedelta(minutes=5)
                            dup = Payment.objects.filter(
                                student=student,
                                total_amount=amount,
                                payment_mode=payment_mode,
                                created_at__gte=five_mins_ago,
                                is_reversed=False
                            ).first()
                            if dup:
                                raise _ValidationAbort(('DUP', dup.receipt_number))

                        if amount > due_remaining:
                            raise _ValidationAbort(
                                f"Payment amount (₹{amount:,.0f}) exceeds remaining previous session due balance (₹{due_remaining:,.0f})."
                            )

                        target_session = prev_due.current_session
                        receipt_no = generate_sequential_receipt_number(target_branch, target_session)
                        payment = Payment.objects.create(
                            student=student,
                            branch=target_branch,
                            session=target_session,
                            previous_due=prev_due,
                            receipt_number=receipt_no,
                            total_amount=amount,
                            payment_mode=payment_mode,
                            payment_date=parsed_payment_date,
                            reference_number=reference_number,
                            notes=notes or f"Payment towards carried-forward dues from {prev_due.original_session.name}",
                            received_by=current_user,
                            created_by=current_user,
                        )
                        prev_due.collected_amount += amount
                        prev_due.save()
                except _ValidationAbort as vexc:
                    arg = vexc.args[0] if vexc.args else ''
                    if isinstance(arg, tuple) and arg[0] == 'DUP':
                        messages.warning(
                            request,
                            f"A payment of ₹{amount:,.0f} via {payment_mode} was recorded just now (Receipt #{arg[1]}). If intentional, confirm duplicate payment."
                        )
                        return redirect(f"{request.path}?tab=collect&student_id={student.id}&amount={amount}&confirm_duplicate=true")
                    messages.error(request, str(arg))
                    return redirect(f"{request.path}?tab=collect&student_id={student.id}")

                invalidate_financial_cache()
                invalidate_student_cache()

                # Automatic WhatsApp Receipt Dispatch Trigger
                inst_settings = get_institute_settings_dict()
                auto_whatsapp = (
                    inst_settings.get('whatsapp_enabled', 'true') != 'false' and
                    inst_settings.get('whatsapp_receipt_auto', 'true') != 'false'
                )
                target_phone = student.parent_phone or student.student_phone
                whatsapp_dispatched = False
                if auto_whatsapp and target_phone:
                    b_brand = get_branch_branding(target_branch)
                    remaining_prev = max(MONEY_ZERO, prev_due.outstanding_amount - prev_due.collected_amount)
                    other_dues, _, overall_pend = get_student_multi_session_dues_breakdown(
                        student,
                        exclude_previous_due_id=prev_due.id,
                        current_balance=remaining_prev,
                    )
                    rcpt_msg = build_receipt_whatsapp_message(
                        institute_name=b_brand['class_name'],
                        student_name=student.full_name,
                        student_code=student.student_code or '',
                        roll_number=active_adm.roll_number if active_adm else '',
                        standard=f"Carried Dues ({prev_due.original_session.name})",
                        receipt_number=receipt_no,
                        total_amount=float(amount),
                        payment_date=parsed_payment_date.strftime('%d-%b-%Y'),
                        payment_mode=payment_mode,
                        reference_number=reference_number or '',
                        remaining_balance=float(remaining_prev),
                        branch_name=b_brand['branch_name'],
                        helpline=b_brand['phone'] or inst_settings.get('whatsapp_sender_phone', '+91 98814 65883'),
                        session_name=prev_due.original_session.name if prev_due.original_session else '',
                        other_sessions_dues=other_dues,
                        overall_pending=float(overall_pend),
                    )
                    disp_res = dispatch_whatsapp_message(
                        recipient=target_phone,
                        message=rcpt_msg,
                        message_type='PAYMENT_RECEIPT',
                        recipient_name=student.full_name,
                        entity_id=receipt_no,
                        sent_by=request.current_user.name if hasattr(request, 'current_user') and request.current_user else 'Staff'
                    )
                    whatsapp_dispatched = disp_res.get('success', False)

                if whatsapp_dispatched:
                    messages.success(request, f"Payment of ₹{amount:,.0f} recorded! Receipt #{receipt_no} generated. 📱 WhatsApp receipt dispatched to +{target_phone}.")
                else:
                    messages.success(request, f"Payment of ₹{amount:,.0f} recorded! Receipt #{receipt_no} generated.")
                return redirect(f"{request.path}?tab=history&q={receipt_no}&open_receipt={payment.id}")

            # Route B: Admission Installment Payment (locked inside atomic transaction)
            target_adm = None
            if admission_id:
                target_adm = student.admissions.filter(id=admission_id).first()
            if not target_adm:
                target_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.first()

            if not target_adm:
                messages.error(request, "Student has no admission records.")
                return redirect('fee_collect')

            if not is_user_authorized_for_branch(current_user, target_adm.branch_id):
                messages.error(request, "Access Denied: You cannot collect fees for enrollments outside your assigned branch.")
                return redirect('fee_collect')

            next_due_datetime = None
            if next_due_date_str:
                try:
                    next_due_datetime = parse_form_date(next_due_date_str)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect(f"{request.path}?tab=collect&student_id={student.id}")

            payment_scope = request.POST.get('payment_scope', 'COMBINED').strip().upper()
            extra_charge_id = request.POST.get('extra_charge_id', '').strip() or None

            try:
                payment, remaining_after = _record_admission_and_extra_payment(
                    student=student,
                    target_adm=target_adm,
                    amount=amount,
                    payment_mode=payment_mode,
                    parsed_payment_date=parsed_payment_date,
                    reference_number=reference_number,
                    notes=notes,
                    next_due_datetime=next_due_datetime,
                    current_user=current_user,
                    payment_scope=payment_scope,
                    extra_charge_id=extra_charge_id,
                    allow_duplicate=allow_duplicate,
                )
            except _ValidationAbort as vexc:
                arg = vexc.args[0] if vexc.args else ''
                if isinstance(arg, tuple) and arg[0] == 'DUP':
                    messages.warning(
                        request,
                        f"A payment of ₹{amount:,.0f} via {payment_mode} was recorded just now (Receipt #{arg[1]}). If intentional, confirm duplicate payment."
                    )
                    return redirect(f"{request.path}?tab=collect&student_id={student.id}&amount={amount}&confirm_duplicate=true")
                messages.error(request, str(arg))
                return redirect(f"{request.path}?tab=collect&student_id={student.id}")

            receipt_no = payment.receipt_number
            invalidate_financial_cache()
            invalidate_student_cache(student.id)

            # Automatic WhatsApp Receipt Dispatch Trigger
            inst_settings = get_institute_settings_dict()
            auto_whatsapp = (
                inst_settings.get('whatsapp_enabled', 'true') != 'false' and
                inst_settings.get('whatsapp_receipt_auto', 'true') != 'false'
            )
            target_phone = student.parent_phone or student.student_phone
            whatsapp_dispatched = False
            if auto_whatsapp and target_phone:
                b_brand = get_branch_branding(payment.branch or (target_adm.branch if target_adm else None))
                other_dues, _, overall_pend = get_student_multi_session_dues_breakdown(
                    student,
                    exclude_admission_id=target_adm.id if target_adm else None,
                    current_balance=remaining_after,
                )
                rcpt_msg = build_receipt_whatsapp_message(
                    institute_name=b_brand['class_name'],
                    student_name=student.full_name,
                    student_code=student.student_code or '',
                    roll_number=target_adm.roll_number if target_adm else '',
                    standard=target_adm.standard if target_adm else 'General',
                    receipt_number=receipt_no,
                    total_amount=float(amount),
                    payment_date=parsed_payment_date.strftime('%d-%b-%Y'),
                    payment_mode=payment_mode,
                    reference_number=reference_number or '',
                    remaining_balance=float(remaining_after),
                    branch_name=b_brand['branch_name'],
                    helpline=b_brand['phone'] or inst_settings.get('whatsapp_sender_phone', '+91 98814 65883'),
                    session_name=payment.session.name if payment.session else (target_adm.session.name if target_adm and target_adm.session else ''),
                    other_sessions_dues=other_dues,
                    overall_pending=float(overall_pend),
                )
                disp_res = dispatch_whatsapp_message(
                    recipient=target_phone,
                    message=rcpt_msg,
                    message_type='PAYMENT_RECEIPT',
                    recipient_name=student.full_name,
                    entity_id=receipt_no,
                    sent_by=request.current_user.name if hasattr(request, 'current_user') and request.current_user else 'Staff'
                )
                whatsapp_dispatched = disp_res.get('success', False)

            if whatsapp_dispatched:
                messages.success(request, f"Payment of ₹{amount:,.0f} recorded! Receipt #{receipt_no} generated. 📱 WhatsApp receipt dispatched to +{target_phone}.")
            else:
                messages.success(request, f"Payment of ₹{amount:,.0f} recorded! Receipt #{receipt_no} generated.")
            return redirect(f"{request.path}?tab=history&q={receipt_no}&open_receipt={payment.id}")

    # GET: Assemble View
    tab = request.GET.get('tab', 'collect')
    student_id = request.GET.get('student_id')
    admission_id = request.GET.get('admission_id')
    previous_due_id = request.GET.get('previous_due_id')
    extra_charge_id = request.GET.get('extra_charge_id', '').strip() or None
    requested_scope = request.GET.get('scope', '').strip().upper()
    prefill_amount = request.GET.get('amount', '')
    confirm_duplicate = request.GET.get('confirm_duplicate') == 'true'
    open_receipt_id = request.GET.get('open_receipt')

    branches = Branch.objects.filter(is_active=True).order_by('name')
    sessions = AcademicSession.objects.filter(isActive=True).order_by('-start_date')
    courses = Course.objects.filter(is_active=True).order_by('sort_order', 'name')

    selected_student = None
    target_admission = None
    target_previous_due = None
    all_admissions = []
    installments_data = []
    pending_extra_charges = []
    session_extra_charges = []
    payment_scope = 'COMBINED'
    extra_scope_pending = MONEY_ZERO
    combined_pending = MONEY_ZERO
    target_previous_due_remaining = MONEY_ZERO
    fee_summary = {
        'total_fees': MONEY_ZERO,
        'net_payable': MONEY_ZERO,
        'net_session_fees': MONEY_ZERO,
        'tuition_paid': MONEY_ZERO,
        'tuition_pending': MONEY_ZERO,
        'session_extra_total': MONEY_ZERO,
        'session_extra_paid': MONEY_ZERO,
        'session_extra_pending': MONEY_ZERO,
        'total_paid': MONEY_ZERO,
        'paid_fees': MONEY_ZERO,
        'session_pending': MONEY_ZERO,
        'pending_fees': MONEY_ZERO,
        'other_sessions_pending': MONEY_ZERO,
        'previous_dues_pending': MONEY_ZERO,
        'overall_pending': MONEY_ZERO,
        'lifetime_total_fees': MONEY_ZERO,
        'lifetime_paid_fees': MONEY_ZERO,
        'lifetime_pending_fees': MONEY_ZERO,
    }
    amount_in_words = ''

    if student_id:
        selected_student = Student.objects.filter(id=student_id).prefetch_related(
            'admissions__branch', 'admissions__session', 'admissions__fee_plan__installments__allocations__payment',
            'previous_dues__original_session', 'previous_dues__current_session', 'payments',
            'extra_charges__category', 'extra_charges__admission', 'extra_charges__session',
        ).first()
        if selected_student and not is_user_authorized_for_student(current_user, selected_student):
            messages.error(request, "Access Denied: You are not authorized to collect fees for students outside your assigned branch.")
            selected_student = None

        if selected_student:
            scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
            if admission_id:
                target_admission = selected_student.admissions.filter(id=admission_id).first()
            if not target_admission:
                if scope_s_id and scope_s_id != 'ALL':
                    target_admission = selected_student.admissions.filter(session_id=scope_s_id).first()
                if not target_admission and scope_b_id and scope_b_id != 'ALL':
                    target_admission = selected_student.admissions.filter(branch_id=scope_b_id).first()
            if not target_admission:
                target_admission = selected_student.admissions.filter(is_active=True).order_by('-created_at').first() or selected_student.admissions.first()

            # Multi-session tab switcher data
            admissions_qs = selected_student.admissions.select_related('branch', 'session', 'fee_plan').prefetch_related(
                'payments', 'fee_plan__installments', 'fee_plan__installments__allocations__payment'
            ).order_by('-created_at')
            all_admissions = list(admissions_qs)

            if previous_due_id:
                previous_due_filter = {'id': previous_due_id}
                if target_admission:
                    previous_due_filter['current_session_id'] = target_admission.session_id
                elif scope_s_id and scope_s_id != 'ALL':
                    previous_due_filter['current_session_id'] = scope_s_id
                target_previous_due = selected_student.previous_dues.filter(**previous_due_filter).first()

            if target_previous_due:
                target_previous_due_remaining = max(
                    MONEY_ZERO,
                    (target_previous_due.outstanding_amount or MONEY_ZERO) - (target_previous_due.collected_amount or MONEY_ZERO)
                )
            else:
                target_previous_due_remaining = MONEY_ZERO

            financials = _build_student_profile_financials(
                selected_student,
                current_adm=target_admission,
                admissions_list=all_admissions,
                scope_s_id=scope_s_id,
            )
            fee_summary = financials['fee_summary']
            session_extra_charges = financials['current_extra_charges']
            unassigned_extra_charges = financials['unassigned_extra_charges']

            eligible_extra_charges = (
                list(session_extra_charges) + list(unassigned_extra_charges)
                if target_admission
                else list(unassigned_extra_charges)
            )
            pending_extra_charges = [c for c in eligible_extra_charges if c.balance_remaining > MONEY_ZERO]

            tuition_pend = fee_summary.get('tuition_pending', MONEY_ZERO)
            extra_scope_pending = sum((c.balance_remaining for c in pending_extra_charges), MONEY_ZERO)
            combined_pending = tuition_pend + extra_scope_pending

            if requested_scope in ('COMBINED', 'TUITION', 'EXTRA_CHARGE'):
                payment_scope = requested_scope
            elif extra_charge_id:
                payment_scope = 'EXTRA_CHARGE'
            elif tuition_pend <= MONEY_ZERO and extra_scope_pending > MONEY_ZERO:
                payment_scope = 'EXTRA_CHARGE'
            elif extra_scope_pending <= MONEY_ZERO:
                payment_scope = 'TUITION'
            else:
                payment_scope = 'COMBINED'

            if not prefill_amount:
                if target_previous_due and target_previous_due_remaining > MONEY_ZERO:
                    default_amt = target_previous_due_remaining
                elif payment_scope == 'EXTRA_CHARGE':
                    if extra_charge_id:
                        matched_ch = next((c for c in pending_extra_charges if str(c.id) == str(extra_charge_id)), None)
                        default_amt = matched_ch.balance_remaining if matched_ch else extra_scope_pending
                    else:
                        default_amt = extra_scope_pending
                elif payment_scope == 'TUITION':
                    default_amt = tuition_pend
                else:
                    default_amt = combined_pending
                if default_amt > MONEY_ZERO:
                    prefill_amount = str(int(default_amt)) if default_amt == int(default_amt) else f"{default_amt:.2f}"

            if prefill_amount:
                try:
                    amount_in_words = number_to_words_inr(float(prefill_amount))
                except Exception:
                    pass

            fp = getattr(target_admission, 'fee_plan', None) if target_admission else None
            if fp:
                for inst in sorted(fp.installments.all(), key=lambda x: x.installment_no):
                    inst_paid = sum(a.allocated_amount for a in inst.allocations.all() if not a.payment.is_reversed)
                    inst_bal = max(MONEY_ZERO, inst.amount_due - inst_paid)
                    is_cleared = inst_bal <= 0 or tuition_pend <= 0
                    status = 'PAID' if is_cleared else inst.status
                    installments_data.append({
                        'installment': inst,
                        'paid': inst_paid,
                        'balance': inst_bal,
                        'is_cleared': is_cleared,
                        'status': status,
                    })

    # History Tab Assembly
    payments_qs = Payment.objects.select_related(
        'student', 'branch', 'session', 'admission', 'previous_due', 'received_by', 'created_by', 'reversed_by'
    ).prefetch_related('allocations__installment', 'extra_charge_allocations__extra_charge__category').order_by('-payment_date', '-created_at')

    # Filters with Scope Isolation
    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
    q_search = request.GET.get('q', '').strip()
    filter_mode = request.GET.get('payment_mode', 'ALL')
    raw_head = request.GET.get('head', 'ALL').strip().upper()
    if raw_head in ('TUITION', 'TUITION_ONLY', 'FEE_PLAN', 'INSTALLMENT'):
        filter_head = 'TUITION'
    elif raw_head in ('EXTRA', 'EXTRA_ONLY', 'EXTRA_CHARGE', 'EXTRA_CHARGES', 'ADDON', 'ADDONS'):
        filter_head = 'EXTRA'
    elif raw_head in ('COMBINED', 'MIXED'):
        filter_head = 'COMBINED'
    else:
        filter_head = 'ALL'

    if current_user and current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        filter_branch = scope_b_id
    else:
        filter_branch = request.GET.get('branch_id')
        if filter_branch is None:
            filter_branch = scope_b_id

    filter_session = request.GET.get('session_id')
    if filter_session is None or filter_session == 'CURRENT':
        filter_session = scope_s_id

    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()

    if filter_branch and filter_branch != 'ALL':
        payments_qs = payments_qs.filter(branch_id=filter_branch)
    if filter_session and filter_session != 'ALL':
        payments_qs = payments_qs.filter(session_id=filter_session)
    if filter_mode and filter_mode != 'ALL':
        payments_qs = payments_qs.filter(payment_mode=filter_mode)
    if filter_head == 'TUITION':
        payments_qs = payments_qs.filter(
            Q(extra_charge_amount__isnull=True) |
            Q(extra_charge_amount__lte=MONEY_ZERO) |
            Q(total_amount__gt=Coalesce(F('extra_charge_amount'), Value(MONEY_ZERO)))
        )
    elif filter_head == 'EXTRA':
        payments_qs = payments_qs.filter(extra_charge_amount__gt=MONEY_ZERO)
    elif filter_head == 'COMBINED':
        payments_qs = payments_qs.filter(
            extra_charge_amount__gt=MONEY_ZERO,
            total_amount__gt=Coalesce(F('extra_charge_amount'), Value(MONEY_ZERO))
        )

    if date_from:
        try:
            d_from = timezone.make_aware(datetime.strptime(date_from, '%Y-%m-%d'))
            payments_qs = payments_qs.filter(payment_date__gte=d_from)
        except Exception:
            pass

    if date_to:
        try:
            d_to = timezone.make_aware(datetime.strptime(date_to, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
            payments_qs = payments_qs.filter(payment_date__lte=d_to)
        except Exception:
            pass

    if q_search:
        payments_qs = payments_qs.filter(
            Q(receipt_number__icontains=q_search) |
            Q(student__full_name__icontains=q_search) |
            Q(student__student_code__icontains=q_search) |
            Q(student__parent_phone__icontains=q_search) |
            Q(reference_number__icontains=q_search) |
            Q(admission__roll_number__icontains=q_search) |
            Q(admission__standard__icontains=q_search)
        )

    # Server-Side Column Sorting
    sort_by = request.GET.get('sort', '').lower()
    sort_dir = request.GET.get('dir', 'desc').lower()
    sort_map = {
        'receipt': 'receipt_number',
        'date': 'payment_date',
        'student': 'student__full_name',
        'roll': 'admission__roll_number',
        'class': 'admission__standard',
        'branch': 'branch__name',
        'mode': 'payment_mode',
        'amount': 'total_amount',
        'status': 'is_reversed',
    }
    if sort_by in sort_map:
        field = sort_map[sort_by]
        prefix = '-' if sort_dir == 'desc' else ''
        payments_qs = payments_qs.order_by(f"{prefix}{field}")
    else:
        payments_qs = payments_qs.order_by('-payment_date', '-created_at')

    # Export handling (Excel / PDF)
    export_type = request.GET.get('export', '').lower()
    if export_type in ('excel', 'pdf'):
        if not has_permission(current_user, 'can_export_reports'):
            messages.error(request, "Access Denied: You do not have permission to export payment ledgers.")
            return HttpResponse("Access Denied: You do not have permission to export payment ledgers.", status=403)
        export_payments = list(payments_qs)
        branch_name_label = 'All Branches'
        if filter_branch and filter_branch != 'ALL':
            b_match = Branch.objects.filter(id=filter_branch).first()
            if b_match:
                branch_name_label = b_match.name

        session_name_label = 'All Sessions'
        if filter_session and filter_session != 'ALL':
            s_match = AcademicSession.objects.filter(id=filter_session).first()
            if s_match:
                session_name_label = s_match.name

        today_str = timezone.now().strftime("%d_%b_%Y")
        split_head_arg = filter_head if filter_head in ('TUITION', 'EXTRA') else 'COMBINED'
        for p in export_payments:
            sp = _split_payment_by_head(p, split_head_arg)
            p.report_head_type = sp['head_type']
            p.report_head_label = sp['head_label']
            p.report_tuition_amount = sp['tuition_amount']
            p.report_extra_amount = sp['extra_amount']
            p.report_effective_amount = sp['effective_amount']
            p.report_extra_items = sp['extra_items_summary']

        head_label_map = {
            'ALL': 'All Fee Heads (Tuition + Extra)',
            'TUITION': 'Tuition Fees Only',
            'EXTRA': 'Extra Charges & Add-ons Only',
            'COMBINED': 'Combined Receipts (Tuition + Extra)',
        }
        meta = {
            'branch_name': branch_name_label,
            'session_name': session_name_label,
            'head': filter_head,
            'head_label': head_label_map.get(filter_head, 'All Fee Heads'),
        }

        if export_type == 'excel':
            excel_bytes = export_payments_to_excel(export_payments, meta)
            filename = f"Fee_Collections_Ledger_{branch_name_label.replace(' ', '_')}_{today_str}.xlsx"
            response = HttpResponse(
                excel_bytes,
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response

        elif export_type == 'pdf':
            pdf_bytes = export_payments_to_pdf(export_payments, meta)
            filename = f"Fee_Collections_Ledger_{branch_name_label.replace(' ', '_')}_{today_str}.pdf"
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response

    try:
        page_size = int(request.GET.get('page_size', 25))
        if page_size not in (10, 25, 50, 100):
            page_size = 25
    except (TypeError, ValueError):
        page_size = 25

    try:
        page_num = int(request.GET.get('page', 1))
    except (TypeError, ValueError):
        page_num = 1

    paginator = Paginator(payments_qs, page_size)
    try:
        page_obj = paginator.get_page(page_num)
    except Exception:
        page_obj = paginator.get_page(1)

    split_head_arg = filter_head if filter_head in ('TUITION', 'EXTRA') else 'COMBINED'
    for p in page_obj:
        sp = _split_payment_by_head(p, split_head_arg)
        p.report_head_type = sp['head_type']
        p.report_head_label = sp['head_label']
        p.report_tuition_amount = sp['tuition_amount']
        p.report_extra_amount = sp['extra_amount']
        p.report_effective_amount = sp['effective_amount']
        p.report_extra_items = sp['extra_items_summary']

    local_now = timezone.localtime()
    local_today = local_now.date()
    start_of_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_of_today = local_now.replace(hour=23, minute=59, second=59, microsecond=999999)

    active_history_qs = payments_qs.filter(is_reversed=False)
    aggs_all = active_history_qs.aggregate(
        tot_full=Coalesce(Sum('total_amount'), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
        tot_tuition=Coalesce(Sum(F('total_amount') - Coalesce(F('extra_charge_amount'), Value(MONEY_ZERO))), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
        tot_extra=Coalesce(Sum(Coalesce(F('extra_charge_amount'), Value(MONEY_ZERO))), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
    )
    today_payments_qs = active_history_qs.filter(
        Q(payment_date__range=[start_of_today, end_of_today]) | Q(payment_date__date=local_today)
    ).distinct()
    aggs_today = today_payments_qs.aggregate(
        tot_full=Coalesce(Sum('total_amount'), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
        tot_tuition=Coalesce(Sum(F('total_amount') - Coalesce(F('extra_charge_amount'), Value(MONEY_ZERO))), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
        tot_extra=Coalesce(Sum(Coalesce(F('extra_charge_amount'), Value(MONEY_ZERO))), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2))),
    )

    if filter_head == 'TUITION':
        total_collected_sum = aggs_all['tot_tuition'] or MONEY_ZERO
        today_collected_sum = aggs_today['tot_tuition'] or MONEY_ZERO
        total_tuition_sum = total_collected_sum
        total_extra_sum = MONEY_ZERO
    elif filter_head == 'EXTRA':
        total_collected_sum = aggs_all['tot_extra'] or MONEY_ZERO
        today_collected_sum = aggs_today['tot_extra'] or MONEY_ZERO
        total_tuition_sum = MONEY_ZERO
        total_extra_sum = total_collected_sum
    else:
        total_collected_sum = aggs_all['tot_full'] or MONEY_ZERO
        today_collected_sum = aggs_today['tot_full'] or MONEY_ZERO
        total_tuition_sum = aggs_all['tot_tuition'] or MONEY_ZERO
        total_extra_sum = aggs_all['tot_extra'] or MONEY_ZERO

    total_receipts_count = payments_qs.count()
    reversed_receipts_count = payments_qs.filter(is_reversed=True).count()

    context = {
        'active_tab': tab,
        'selected_student': selected_student,
        'student_id': student_id,
        'target_admission': target_admission,
        'target_previous_due': target_previous_due,
        'target_previous_due_remaining': target_previous_due_remaining,
        'all_admissions': all_admissions,
        'prefill_amount': prefill_amount,
        'confirm_duplicate': confirm_duplicate,
        'amount_in_words': amount_in_words,
        'fee_summary': fee_summary,
        'installments_data': installments_data,
        'pending_extra_charges': pending_extra_charges,
        'session_extra_charges': session_extra_charges,
        'payment_scope': payment_scope,
        'selected_extra_charge_id': extra_charge_id or '',
        'extra_scope_pending': extra_scope_pending,
        'combined_pending': combined_pending,
        'payments': page_obj,
        'page_obj': page_obj,
        'paginator': paginator,
        'open_receipt_id': open_receipt_id,
        'kpis': {
            'total_collected': total_collected_sum,
            'total_tuition': total_tuition_sum,
            'total_extra': total_extra_sum,
            'today_collected': today_collected_sum,
            'total_receipts': total_receipts_count,
            'reversed_receipts': reversed_receipts_count,
        },
        'branches': branches,
        'sessions': sessions,
        'courses': courses,
        'filters': {
            'q': q_search,
            'payment_mode': filter_mode,
            'head': filter_head,
            'branch_id': filter_branch,
            'session_id': filter_session,
            'date_from': date_from,
            'date_to': date_to,
            'sort': sort_by,
            'dir': sort_dir,
            'page_size': page_size,
            'page': page_num,
        },
    }
    return render(request, 'fee_collect.html', context)


def collect_fee_modal_view(request, student_id):
    """
    Renders and processes standalone Collect Fee modal dialog via HTMX directly on Student Profile.
    Does NOT redirect away from student profile.
    Maintains pure independent session accounting with cross-branch isolation.
    """
    current_user = _resolve_current_user(request)
    if not has_permission(current_user, 'can_collect_fees'):
        if request.headers.get('HX-Request'):
            return HttpResponse('<div class="p-6 text-rose-600 font-bold text-center">Access Denied: You do not have permission to collect fees.</div>', status=403)
        messages.error(request, "Access Denied: You do not have permission to collect fees.")
        return redirect('dashboard')

    student = get_object_or_404(Student, id=student_id)
    if not is_user_authorized_for_student(current_user, student):
        if request.headers.get('HX-Request'):
            return HttpResponse('<div class="p-6 text-rose-600 font-bold text-center">Access Denied: You cannot collect fees for students outside your assigned branch.</div>', status=403)
        messages.error(request, "Access Denied: You cannot collect fees for students outside your assigned branch.")
        return redirect('students_list')

    # Multi-session data for student
    admissions_qs = student.admissions.select_related('branch', 'session', 'fee_plan').prefetch_related(
        'payments', 'fee_plan__installments', 'fee_plan__installments__allocations__payment'
    ).order_by('-created_at')
    all_admissions = list(admissions_qs)

    def _compute_modal_scope_context(target_adm_obj, requested_scope='', extra_charge_id_val=None):
        fin = _build_student_profile_financials(
            student,
            current_adm=target_adm_obj,
            admissions_list=all_admissions,
        )
        fs = fin['fee_summary']
        sess_charges = fin['current_extra_charges']
        unass_charges = fin['unassigned_extra_charges']
        eligible = (
            list(sess_charges) + list(unass_charges)
            if target_adm_obj
            else list(unass_charges)
        )
        pend_extra_list = [c for c in eligible if c.balance_remaining > MONEY_ZERO]
        t_pend = fs['tuition_pending']
        e_pend = sum((c.balance_remaining for c in pend_extra_list), MONEY_ZERO)
        comb_pend = t_pend + e_pend
        req_sc = str(requested_scope or '').strip().upper()
        ex_id = str(extra_charge_id_val or '').strip() or None
        if req_sc in ('COMBINED', 'TUITION', 'EXTRA_CHARGE'):
            p_scope = req_sc
        elif ex_id:
            p_scope = 'EXTRA_CHARGE'
        elif t_pend <= MONEY_ZERO and e_pend > MONEY_ZERO:
            p_scope = 'EXTRA_CHARGE'
        elif e_pend <= MONEY_ZERO:
            p_scope = 'TUITION'
        else:
            p_scope = 'COMBINED'
        return {
            'fin': fin,
            'fs': fs,
            'pend_extra_list': pend_extra_list,
            'tuition_pending': t_pend,
            'extra_scope_pending': e_pend,
            'combined_pending': comb_pend,
            'payment_scope': p_scope,
            'extra_charge_id': ex_id or '',
        }

    if request.method == 'POST':
        admission_id = request.POST.get('admission_id')
        target_adm = None
        if admission_id:
            target_adm = student.admissions.filter(id=admission_id).first()
        if not target_adm:
            target_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.first()
        if target_adm and not is_user_authorized_for_branch(current_user, target_adm.branch_id):
            if request.headers.get('HX-Request'):
                return HttpResponse('<div class="p-6 text-rose-600 font-bold text-center">Access Denied: You cannot collect fees for enrollments outside your assigned branch.</div>', status=403)
            messages.error(request, "Access Denied: You cannot collect fees outside your assigned branch.")
            return redirect('students_list')

        requested_scope = request.POST.get('payment_scope', '').strip().upper()
        extra_charge_id = request.POST.get('extra_charge_id', '').strip() or None
        scope_ctx = _compute_modal_scope_context(target_adm, requested_scope, extra_charge_id)
        fs = scope_ctx['fs']

        amount_str = request.POST.get('amount', '').strip()
        payment_mode = request.POST.get('payment_mode', 'UPI').strip().upper()
        reference_number = (request.POST.get('reference_number', '').strip()[:100]) or None
        payment_date_str = request.POST.get('payment_date', '').strip()
        next_due_date_str = request.POST.get('next_due_date', '').strip() or None
        notes = request.POST.get('notes', '').strip() or None

        form_error = None
        amount = MONEY_ZERO
        if payment_mode not in VALID_PAYMENT_MODES:
            form_error = "Invalid payment mode selected."
        if not form_error:
            try:
                amount = parse_non_negative_money(amount_str, allow_blank=False)
                if amount <= MONEY_ZERO:
                    form_error = "Payment amount must be greater than zero."
            except ValueError as exc:
                form_error = str(exc)

        parsed_payment_date = timezone.now()
        if not form_error and payment_date_str:
            try:
                date_only = parse_form_date(payment_date_str)
                # Combine user-selected date with current time so receipts
                # don't all show midnight (12:00 AM).
                now_local = timezone.localtime(timezone.now())
                parsed_payment_date = date_only.replace(
                    hour=now_local.hour,
                    minute=now_local.minute,
                    second=now_local.second,
                    microsecond=now_local.microsecond,
                )
            except ValueError as exc:
                form_error = str(exc)

        next_due_datetime = None
        if not form_error and next_due_date_str:
            try:
                next_due_datetime = parse_form_date(next_due_date_str)
            except ValueError as exc:
                form_error = f"Invalid next due date: {exc}"

        def _render_modal_error(err_msg):
            context = {
                'student': student,
                'current_admission': target_adm,
                'all_admissions': all_admissions,
                'agreed_fees': fs['net_session_fees'],
                'paid_fees': fs['total_paid'],
                'pending_fees': fs['session_pending'],
                'tuition_agreed': fs['net_payable'],
                'tuition_paid': fs['tuition_paid'],
                'tuition_pending': scope_ctx['tuition_pending'],
                'session_extra_total': fs['session_extra_total'],
                'session_extra_paid': fs['session_extra_paid'],
                'session_extra_pending': fs['session_extra_pending'],
                'extra_scope_pending': scope_ctx['extra_scope_pending'],
                'combined_pending': scope_ctx['combined_pending'],
                'pending_extra_charges': scope_ctx['pend_extra_list'],
                'payment_scope': scope_ctx['payment_scope'],
                'selected_extra_charge_id': scope_ctx['extra_charge_id'],
                'other_sessions_pending': fs['other_sessions_pending'],
                'overall_pending': fs['overall_pending'],
                'amount_to_pay': amount_str,
                'form_error': err_msg,
            }
            return render(request, 'modals/collect_fee_modal.html', context)

        if form_error:
            return _render_modal_error(form_error)

        if not target_adm and scope_ctx['payment_scope'] != 'EXTRA_CHARGE':
            return _render_modal_error("Student has no active enrollment record for fee collection.")

        current_user = _resolve_current_user(request)

        try:
            payment, remaining_after = _record_admission_and_extra_payment(
                student=student,
                target_adm=target_adm,
                amount=amount,
                payment_mode=payment_mode,
                parsed_payment_date=parsed_payment_date,
                reference_number=reference_number,
                notes=notes,
                next_due_datetime=next_due_datetime,
                current_user=current_user,
                payment_scope=scope_ctx['payment_scope'],
                extra_charge_id=scope_ctx['extra_charge_id'],
                allow_duplicate=True,
            )
        except _ValidationAbort as vexc:
            return _render_modal_error(str(vexc))

        receipt_no = payment.receipt_number
        invalidate_financial_cache()
        invalidate_student_cache(student.id)

        # Automatic WhatsApp Receipt Dispatch Trigger
        inst_settings = get_institute_settings_dict()
        auto_whatsapp = (
            inst_settings.get('whatsapp_enabled', 'true') != 'false' and
            inst_settings.get('whatsapp_receipt_auto', 'true') != 'false'
        )
        whatsapp_dispatched = False
        whatsapp_url = None
        target_phone = student.parent_phone or student.student_phone
        if target_phone:
            b_brand = get_branch_branding(payment.branch or (target_adm.branch if target_adm else None))
            other_dues, _, overall_pend = get_student_multi_session_dues_breakdown(
                student,
                exclude_admission_id=target_adm.id if target_adm else None,
                current_balance=remaining_after,
            )
            rcpt_msg = build_receipt_whatsapp_message(
                institute_name=b_brand['class_name'],
                student_name=student.full_name,
                student_code=student.student_code or '',
                roll_number=target_adm.roll_number if target_adm else '',
                standard=target_adm.standard if target_adm else 'General',
                receipt_number=receipt_no,
                total_amount=float(amount),
                payment_date=parsed_payment_date.strftime('%d-%b-%Y'),
                payment_mode=payment_mode,
                reference_number=reference_number or '',
                remaining_balance=float(remaining_after),
                branch_name=b_brand['branch_name'],
                helpline=b_brand['phone'] or inst_settings.get('whatsapp_sender_phone', '+91 98814 65883'),
                session_name=payment.session.name if payment.session else (target_adm.session.name if target_adm and target_adm.session else ''),
                other_sessions_dues=other_dues,
                overall_pending=float(overall_pend),
            )
            whatsapp_url = generate_whatsapp_url(target_phone, rcpt_msg)
            if auto_whatsapp:
                disp_res = dispatch_whatsapp_message(
                    recipient=target_phone,
                    message=rcpt_msg,
                    message_type='PAYMENT_RECEIPT',
                    recipient_name=student.full_name,
                    entity_id=receipt_no,
                    sent_by=request.current_user.name if hasattr(request, 'current_user') and request.current_user else 'Staff'
                )
                whatsapp_dispatched = disp_res.get('success', False)

        context = {
            'student': student,
            'current_admission': target_adm,
            'all_admissions': all_admissions,
            'payment': payment,
            'allocations': list(payment.allocations.select_related('installment').all()),
            'extra_allocations': list(payment.extra_charge_allocations.select_related('extra_charge', 'extra_charge__category').all()),
            'amount_paid': amount,
            'remaining_after': remaining_after,
            'whatsapp_dispatched': whatsapp_dispatched,
            'whatsapp_url': whatsapp_url,
            'success': True,
        }
        return render(request, 'modals/collect_fee_modal.html', context)

    # GET Request
    admission_id = request.GET.get('admission_id')
    initial_amount = request.GET.get('amount')
    extra_charge_id = request.GET.get('extra_charge_id', '').strip() or None
    requested_scope = request.GET.get('scope', '').strip().upper()

    target_adm = None
    if admission_id:
        target_adm = student.admissions.filter(id=admission_id).first()
    if not target_adm:
        target_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.first()
    if target_adm and not is_user_authorized_for_branch(current_user, target_adm.branch_id):
        return HttpResponse('<div class="p-6 text-rose-600 font-bold text-center">Access Denied: You cannot collect fees for enrollments outside your assigned branch.</div>', status=403)

    scope_ctx = _compute_modal_scope_context(target_adm, requested_scope, extra_charge_id)
    fs = scope_ctx['fs']
    pend_extra_list = scope_ctx['pend_extra_list']
    p_scope = scope_ctx['payment_scope']

    amount_to_pay = initial_amount
    if not amount_to_pay or amount_to_pay == '0':
        if p_scope == 'EXTRA_CHARGE':
            if extra_charge_id:
                matched_ch = next((c for c in pend_extra_list if str(c.id) == str(extra_charge_id)), None)
                amount_to_pay = matched_ch.balance_remaining if matched_ch else scope_ctx['extra_scope_pending']
            else:
                amount_to_pay = scope_ctx['extra_scope_pending']
        elif p_scope == 'TUITION':
            amount_to_pay = scope_ctx['tuition_pending']
        else:
            amount_to_pay = scope_ctx['combined_pending']

    context = {
        'student': student,
        'current_admission': target_adm,
        'all_admissions': all_admissions,
        'agreed_fees': fs['net_session_fees'],
        'paid_fees': fs['total_paid'],
        'pending_fees': fs['session_pending'],
        'tuition_agreed': fs['net_payable'],
        'tuition_paid': fs['tuition_paid'],
        'tuition_pending': scope_ctx['tuition_pending'],
        'session_extra_total': fs['session_extra_total'],
        'session_extra_paid': fs['session_extra_paid'],
        'session_extra_pending': fs['session_extra_pending'],
        'extra_scope_pending': scope_ctx['extra_scope_pending'],
        'combined_pending': scope_ctx['combined_pending'],
        'pending_extra_charges': pend_extra_list,
        'payment_scope': p_scope,
        'selected_extra_charge_id': scope_ctx['extra_charge_id'],
        'other_sessions_pending': fs['other_sessions_pending'],
        'overall_pending': fs['overall_pending'],
        'amount_to_pay': amount_to_pay,
    }
    return render(request, 'modals/collect_fee_modal.html', context)


def api_student_fee_search_view(request):
    """
    HTMX live student autocomplete search endpoint for Fee Collection screen.
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return HttpResponse('Unauthorized', status=401)
    if not (has_permission(current_user, 'can_collect_fees') or has_permission(current_user, 'can_view_students')):
        return HttpResponse('Access Denied', status=403)

    q = request.GET.get('q', '').strip()
    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
    if current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        branch_id = scope_b_id
    else:
        branch_id = request.GET.get('branch_id') or scope_b_id
    session_id = request.GET.get('session_id') or scope_s_id

    admissions = StudentAdmission.objects.filter(is_active=True).select_related(
        'student', 'branch', 'session', 'fee_plan'
    ).prefetch_related('payments', 'student__admissions', 'student__extra_charges')

    if branch_id and branch_id != 'ALL':
        admissions = admissions.filter(branch_id=branch_id)
    if session_id and session_id != 'ALL':
        admissions = admissions.filter(session_id=session_id)

    if q:
        for term in q.split():
            admissions = admissions.filter(
                Q(student__full_name__icontains=term) |
                Q(roll_number__icontains=term) |
                Q(student__student_code__icontains=term) |
                Q(student__parent_phone__icontains=term) |
                Q(student__student_phone__icontains=term) |
                Q(standard__icontains=term)
            )

    results = []
    for adm in admissions[:15]:
        tot = adm.fee_plan.net_payable if hasattr(adm, 'fee_plan') else MONEY_ZERO
        paid = sum((p.tuition_amount for p in adm.payments.all() if not p.is_reversed), MONEY_ZERO)
        tuition_pend = max(MONEY_ZERO, tot - paid)
        stud_adms = sorted(adm.student.admissions.all(), key=lambda a: a.created_at, reverse=True)
        by_adm_ex, unass_ex, _ = _partition_student_extra_charges(adm.student, stud_adms)
        is_latest = bool(stud_adms and stud_adms[0].id == adm.id)
        adm_ex = list(by_adm_ex.get(adm.id, [])) + (list(unass_ex) if is_latest else [])
        _, _, ex_pend = _sum_extra_charges(adm_ex)
        pending = tuition_pend + ex_pend
        results.append({
            'student_id': adm.student.id,
            'admission_id': adm.id,
            'full_name': adm.student.full_name,
            'student_code': adm.student.student_code,
            'roll_number': adm.roll_number,
            'standard': adm.standard,
            'branch_name': adm.branch.name,
            'pending_fees': pending,
        })

    return render(request, 'includes/fee_search_results.html', {'results': results, 'q': q})


def payment_receipt_modal_view(request, payment_id):
    """
    Renders printable dual-copy fee receipt modal (A4 Student/Office Copy & Thermal 80mm).
    Matches React FeeReceiptModal.tsx.
    """
    current_user = _resolve_current_user(request)
    if not (has_permission(current_user, 'can_collect_fees') or has_permission(current_user, 'can_view_students')):
        return HttpResponse('<div class="p-6 text-rose-600 font-bold text-center">Access Denied: You do not have permission to view receipts.</div>', status=403)

    payment = get_object_or_404(
        Payment.objects.select_related('student', 'branch', 'session', 'admission', 'previous_due', 'received_by', 'created_by', 'reversed_by'),
        id=payment_id
    )

    if not is_user_authorized_for_branch(current_user, payment.branch_id):
        return HttpResponse('<div class="p-6 text-rose-600 font-bold text-center">Access Denied: You cannot view receipts outside your assigned branch.</div>', status=403)

    allocations = payment.allocations.select_related('installment').all()
    extra_allocations = payment.extra_charge_allocations.select_related('extra_charge', 'extra_charge__category').all()

    # Remaining balance for this admission or previous due as of when receipt was issued
    remaining_balance = get_payment_point_in_time_balance(payment)

    amount_in_words = number_to_words_inr(payment.total_amount)

    # Pre-generate WhatsApp message & deep link
    whatsapp_url = None
    target_phone = payment.student.parent_phone or payment.student.student_phone
    b_brand = get_branch_branding(payment.branch)
    if target_phone:
        p_session_name = (
            payment.session.name if payment.session else (payment.admission.session.name if payment.admission and payment.admission.session else '')
        )
        other_dues, _, overall_pend = get_student_multi_session_dues_breakdown(
            payment.student,
            exclude_admission_id=payment.admission_id,
            exclude_previous_due_id=payment.previous_due_id,
            current_balance=remaining_balance,
        )
        msg = build_receipt_whatsapp_message(
            institute_name=b_brand['class_name'],
            student_name=payment.student.full_name,
            student_code=payment.student.student_code,
            roll_number=payment.admission.roll_number if payment.admission else '',
            standard=payment.admission.standard if payment.admission else 'General',
            receipt_number=payment.receipt_number,
            total_amount=payment.total_amount,
            payment_date=timezone.localtime(payment.payment_date).strftime('%d %B %Y') if payment.payment_date else '',
            payment_mode=payment.payment_mode,
            reference_number=payment.reference_number or '',
            remaining_balance=remaining_balance,
            branch_name=b_brand['branch_name'],
            helpline=b_brand['phone'],
            session_name=p_session_name,
            other_sessions_dues=other_dues,
            overall_pending=float(overall_pend),
        )
        whatsapp_url = generate_whatsapp_url(target_phone, msg)

    context = {
        'payment': payment,
        'allocations': allocations,
        'extra_allocations': extra_allocations,
        'remaining_balance': remaining_balance,
        'amount_in_words': amount_in_words,
        'whatsapp_url': whatsapp_url,
        'branch_branding': b_brand,
        'institute_settings': get_institute_settings_dict(),
    }
    return render(request, 'modals/fee_receipt_modal.html', context)


def payment_receipt_print_view(request, payment_id):
    """
    Dedicated full-page printable receipt sheet supporting A4 Dual-Copy,
    Student Slip, Office Slip, and 80mm Thermal Receipt.
    Matches React FeeReceiptModal print output.
    """
    current_user = _resolve_current_user(request)
    if not (has_permission(current_user, 'can_collect_fees') or has_permission(current_user, 'can_view_students')):
        messages.error(request, "Access Denied: You do not have permission to view receipts.")
        return redirect('dashboard')

    payment = get_object_or_404(
        Payment.objects.select_related('student', 'branch', 'session', 'admission', 'previous_due', 'received_by', 'created_by', 'reversed_by'),
        id=payment_id
    )

    if not is_user_authorized_for_branch(current_user, payment.branch_id):
        messages.error(request, "Access Denied: You cannot view or print receipts outside your assigned branch.")
        return redirect('fee_collect')

    allocations = payment.allocations.select_related('installment').all()
    extra_allocations = payment.extra_charge_allocations.select_related('extra_charge', 'extra_charge__category').all()

    remaining_balance = get_payment_point_in_time_balance(payment)

    amount_in_words = number_to_words_inr(payment.total_amount)
    current_mode = request.GET.get('format', 'a4_dual').lower()
    if current_mode not in ['a4_dual', 'student_only', 'office_only', 'thermal']:
        current_mode = 'a4_dual'

    autoprint = request.GET.get('autoprint', '0') == '1'

    whatsapp_url = None
    target_phone = payment.student.parent_phone or payment.student.student_phone
    b_brand = get_branch_branding(payment.branch)
    if target_phone:
        p_session_name = (
            payment.session.name if payment.session else (payment.admission.session.name if payment.admission and payment.admission.session else '')
        )
        other_dues, _, overall_pend = get_student_multi_session_dues_breakdown(
            payment.student,
            exclude_admission_id=payment.admission_id,
            exclude_previous_due_id=payment.previous_due_id,
            current_balance=remaining_balance,
        )
        msg = build_receipt_whatsapp_message(
            institute_name=b_brand['class_name'],
            student_name=payment.student.full_name,
            student_code=payment.student.student_code,
            roll_number=payment.admission.roll_number if payment.admission else '',
            standard=payment.admission.standard if payment.admission else 'General',
            receipt_number=payment.receipt_number,
            total_amount=payment.total_amount,
            payment_date=timezone.localtime(payment.payment_date).strftime('%d %B %Y') if payment.payment_date else '',
            payment_mode=payment.payment_mode,
            reference_number=payment.reference_number or '',
            remaining_balance=remaining_balance,
            branch_name=b_brand['branch_name'],
            helpline=b_brand['phone'],
            session_name=p_session_name,
            other_sessions_dues=other_dues,
            overall_pending=float(overall_pend),
        )
        whatsapp_url = generate_whatsapp_url(target_phone, msg)

    context = {
        'payment': payment,
        'allocations': allocations,
        'extra_allocations': extra_allocations,
        'remaining_balance': remaining_balance,
        'amount_in_words': amount_in_words,
        'current_mode': current_mode,
        'autoprint': autoprint,
        'whatsapp_url': whatsapp_url,
        'branch_branding': b_brand,
        'institute_settings': get_institute_settings_dict(),
    }
    return render(request, 'receipt_print.html', context)


def payment_receipt_void_view(request, payment_id):
    """
    Cancels/refunds an official fee receipt with audit trail.
    Restores student pending dues by increasing outstanding balance.
    """
    current_user = _resolve_current_user(request)

    raw_next = request.POST.get('next') or request.GET.get('next') or request.META.get('HTTP_REFERER') or ''
    if raw_next and url_has_allowed_host_and_scheme(
        raw_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = raw_next
    else:
        next_url = reverse('fee_collect')

    wants_json = 'application/json' in (request.headers.get('Accept') or '')

    if not has_permission(current_user, 'can_void_receipts'):
        if wants_json:
            return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to refund/void receipts.'}, status=403)
        messages.error(request, "Access Denied: You do not have permission to refund/void receipts.")
        return redirect(next_url)

    payment = get_object_or_404(Payment.objects.select_related('student', 'previous_due'), id=payment_id)
    if not is_user_authorized_for_branch(current_user, payment.branch_id):
        if wants_json:
            return JsonResponse({'success': False, 'error': 'Access Denied: You cannot void receipts outside your assigned branch.'}, status=403)
        messages.error(request, "Access Denied: You cannot void receipts outside your assigned branch.")
        return redirect(next_url)
    if payment.is_reversed:
        if wants_json:
            return JsonResponse({'success': False, 'error': f"Receipt #{payment.receipt_number} has already been refunded/reversed."}, status=400)
        messages.warning(request, f"Receipt #{payment.receipt_number} has already been refunded/reversed.")
        return redirect(next_url)

    if request.method == 'POST':
        refund_mode = request.POST.get('refund_mode', 'CASH').strip().upper()
        if refund_mode not in VALID_PAYMENT_MODES:
            refund_mode = 'CASH'
        reversal_reason = request.POST.get('reversal_reason', '').strip()
        if not reversal_reason:
            if wants_json:
                return JsonResponse({'success': False, 'error': 'A specific mandatory reason is required to refund/return collected fees.'}, status=400)
            messages.error(request, "A specific mandatory reason is required to refund/return collected fees.")
            return redirect(next_url)

        try:
            payment = _reverse_payment_atomically(
                payment.id,
                current_user,
                refund_mode,
                reversal_reason,
            )
        except _ValidationAbort as vexc:
            if wants_json:
                return JsonResponse({'success': False, 'error': str(vexc)}, status=400)
            messages.warning(request, str(vexc))
            return redirect(next_url)

        msg = (
            f"Receipt #{payment.receipt_number} of ₹{payment.total_amount:,.0f} has been refunded/returned via {refund_mode}. "
            f"Student pending dues have been increased by ₹{payment.total_amount:,.0f}."
        )
        if wants_json:
            return JsonResponse({'success': True, 'message': msg})

        messages.success(request, msg)
        return redirect(next_url)

    return redirect(next_url)


def fees_dues_view(request):
    """
    Student Fee Dues Register & Defaulters Tracker.
    Matches React DuesPage.tsx with 4 KPI cards, universal search, 5-tab quick filters,
    sorting, date presets, WhatsApp reminders, Excel/PDF exports, and due date updating.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_view_dues'):
        messages.error(request, "Access Denied: You do not have permission to view pending dues.")
        return redirect('dashboard')

    # 1. Handle POST Actions (e.g. Quick Due Date Extension)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'update_due_date':
            if not has_permission(current_user, 'can_edit_students'):
                messages.error(request, "Access Denied: You do not have permission to update installment due dates.")
                return redirect('fees_dues')
            installment_id = request.POST.get('installment_id')
            new_date_str = request.POST.get('due_date', '').strip()
            if installment_id and str(installment_id).startswith(('ex_', 'prev_', 'comb_')):
                messages.warning(request, "Due date extension is only applicable to Tuition Fee Installments.")
                return redirect(request.get_full_path())
            if installment_id and new_date_str:
                try:
                    inst = get_object_or_404(Installment.objects.select_related('fee_plan__admission'), id=installment_id)
                except (ValueError, Exception):
                    messages.warning(request, "Selected due record is not an editable tuition installment.")
                    return redirect(request.get_full_path())
                adm = getattr(getattr(inst, 'fee_plan', None), 'admission', None)
                if not adm or not is_user_authorized_for_branch(current_user, adm.branch_id):
                    messages.error(request, "Access Denied: You cannot update installments outside your assigned branch.")
                    return redirect('fees_dues')
                try:
                    inst.due_date = parse_form_date(new_date_str)
                    inst.save()
                    invalidate_financial_cache()
                    messages.success(request, f"Fee due date for {inst.label} updated to {new_date_str} successfully!")
                except ValueError as e:
                    messages.error(request, f"Failed to update due date: {e}")
            return redirect(request.get_full_path())

    # 2. Extract Query Parameters
    search_query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', 'ALL').upper()
    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
    if current_user and current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        branch_filter = scope_b_id
    else:
        branch_filter = request.GET.get('branch_id')
        if branch_filter is None:
            branch_filter = scope_b_id

    session_filter = request.GET.get('session_id')
    if session_filter is None or session_filter == 'CURRENT':
        session_filter = scope_s_id

    standard_filter = request.GET.get('standard', 'ALL')
    raw_due_head = request.GET.get('due_head', 'ALL').strip().upper()
    if raw_due_head in ('TUITION', 'TUITION_ONLY', 'FEE_PLAN', 'INSTALLMENT'):
        due_head = 'TUITION'
    elif raw_due_head in ('EXTRA', 'EXTRA_ONLY', 'EXTRA_CHARGE', 'EXTRA_CHARGES', 'ADDON', 'ADDONS'):
        due_head = 'EXTRA'
    else:
        due_head = 'ALL'
    raw_view_mode = request.GET.get('view_mode', 'INDIVIDUAL').strip().upper()
    if raw_view_mode in ('COMBINED', 'STUDENT', 'STUDENT_WISE', 'CONSOLIDATED'):
        view_mode = 'COMBINED'
    else:
        view_mode = 'INDIVIDUAL'
    date_preset = request.GET.get('date_preset', 'ALL').upper()
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    sort_field = request.GET.get('sort', 'dueDate')
    sort_direction = request.GET.get('direction', 'asc').lower()
    try:
        page_size = int(request.GET.get('page_size', 25))
        if page_size not in (2, 5, 10, 25, 50, 100, 250, 500):
            if page_size <= 0 or page_size > 1000:
                page_size = 25
    except (TypeError, ValueError):
        page_size = 25

    try:
        page_num = int(request.GET.get('page', 1))
    except (TypeError, ValueError):
        page_num = 1
    export_type = request.GET.get('export', '').lower()

    # 3. Query Admissions
    adm_query = StudentAdmission.objects.filter(is_active=True).select_related(
        'student', 'branch', 'session', 'fee_plan'
    ).prefetch_related(
        'fee_plan__installments',
        'fee_plan__installments__allocations__payment',
        'student__previous_dues',
        'student__previous_dues__original_session',
        'student__admissions__session',
        'student__admissions__fee_plan',
        'student__admissions__payments',
        'student__extra_charges',
        'student__extra_charges__category',
        'student__extra_charges__branch',
        'student__extra_charges__session',
    )

    if branch_filter and branch_filter != 'ALL':
        adm_query = adm_query.filter(branch_id=branch_filter)
    if session_filter and session_filter != 'ALL':
        adm_query = adm_query.filter(session_id=session_filter)
    if standard_filter and standard_filter != 'ALL':
        adm_query = adm_query.filter(standard=standard_filter)

    today = timezone.localtime().date()

    dues_cache_key = build_cache_key('dues', f"raw_v5_{branch_filter}_{session_filter}_{standard_filter}_{today}")
    cached_dues_data = safe_cache_get(dues_cache_key)

    if cached_dues_data is not None:
        raw_dues, _cached_kpis = cached_dues_data
    else:
        raw_dues = []
        visited_ex_ids = set()

        for adm in adm_query:
            student = adm.student

            # Calculate previous dues for this student
            if adm.session_id and session_filter != 'ALL':
                prev_dues_list = [pd for pd in student.previous_dues.all() if pd.current_session_id == adm.session_id]
            else:
                prev_dues_list = list(student.previous_dues.all())
            prev_dues_pending = sum(
                (max(MONEY_ZERO, pd.outstanding_amount - pd.collected_amount) for pd in prev_dues_list),
                MONEY_ZERO
            )

            # Check session fee plan and actual pending for this student
            has_fee_plan = hasattr(adm, 'fee_plan')
            student_session_fee = adm.fee_plan.net_payable if has_fee_plan else MONEY_ZERO
            student_session_paid = sum((p.tuition_amount for p in adm.payments.all() if not p.is_reversed), MONEY_ZERO)
            student_session_pending = max(MONEY_ZERO, student_session_fee - student_session_paid)

            all_stud_adms = sorted(student.admissions.all(), key=lambda a: a.created_at, reverse=True)
            is_latest_adm = bool(all_stud_adms and all_stud_adms[0].id == adm.id)
            by_adm_ex, unass_ex, _ = _partition_student_extra_charges(student, all_stud_adms)
            unass_filtered = [
                c for c in unass_ex
                if (not branch_filter or branch_filter == 'ALL' or not c.branch_id or str(c.branch_id) == str(branch_filter))
                and (not session_filter or session_filter == 'ALL' or not c.session_id or str(c.session_id) == str(session_filter))
            ]
            adm_ex_charges = list(by_adm_ex.get(adm.id, [])) + (unass_filtered if is_latest_adm else [])
            for ch in adm_ex_charges:
                visited_ex_ids.add(ch.id)
            _, _, adm_ex_pend = _sum_extra_charges(adm_ex_charges)
            adm_extra_items_summary = ', '.join(
                _format_extra_charge_label(c)
                for c in adm_ex_charges
                if max(MONEY_ZERO, (c.amount or MONEY_ZERO) - (c.paid_amount or MONEY_ZERO)) > MONEY_ZERO
            )
            student_session_pending_with_extra = student_session_pending + adm_ex_pend

            other_sessions_dues, other_sessions_total, student_overall_pending = get_student_multi_session_dues_breakdown(
                student,
                exclude_admission_id=adm.id,
                current_balance=student_session_pending_with_extra,
            )

            has_pending_installment = False
            if has_fee_plan and student_session_pending > MONEY_ZERO:
                fp = adm.fee_plan
                for inst in sorted(fp.installments.all(), key=lambda x: x.installment_no):
                    paid = sum(
                        a.allocated_amount for a in inst.allocations.all() if not a.payment.is_reversed
                    )
                    balance = min(max(MONEY_ZERO, inst.amount_due - paid), student_session_pending)

                    # STRICT RULE: Cleared / 0 balance installments MUST NEVER appear in dues register
                    if balance <= MONEY_ZERO:
                        continue

                    has_pending_installment = True
                    inst_date = (timezone.localtime(inst.due_date).date() if timezone.is_aware(inst.due_date) else inst.due_date.date()) if inst.due_date else None

                    # Correct Priority: Past due is OVERDUE regardless of token partial payments
                    if not inst_date:
                        computed_status = 'UPCOMING'
                    elif today > inst_date:
                        computed_status = 'OVERDUE'
                    elif paid > 0 and paid < inst.amount_due:
                        computed_status = 'PARTIAL'
                    elif today == inst_date:
                        computed_status = 'DUE'
                    else:
                        computed_status = 'UPCOMING'

                    days_overdue = (today - inst_date).days if inst_date and today > inst_date else 0

                    raw_dues.append({
                        'id': inst.id,
                        'installment_id': inst.id,
                        'installment_no': inst.installment_no,
                        'due_type': 'TUITION',
                        'due_type_label': 'Tuition Fee',
                        'collect_scope': 'TUITION',
                        'label': inst.label,
                        'due_date': inst_date,
                        'due_date_iso': inst_date.strftime('%Y-%m-%d') if inst_date else '',
                        'due_date_str': inst_date.strftime('%Y-%m-%d') if inst_date else '',
                        'due_date_formatted': inst_date.strftime('%d %b %Y') if inst_date else '—',
                        'amount_due': inst.amount_due,
                        'amount_paid': paid,
                        'balance_remaining': balance,
                        'status': computed_status,
                        'days_overdue': days_overdue,
                        'admission_id': adm.id,
                        'branch_id': adm.branch_id,
                        'branch_name': adm.branch.name if adm.branch else '—',
                        'branch_phone': adm.branch.phone if adm.branch else '',
                        'session_id': adm.session_id,
                        'session_name': adm.session.name if adm.session else '—',
                        'student_id': student.id,
                        'student_name': student.full_name,
                        'student_code': student.student_code,
                        'roll_number': adm.roll_number or '—',
                        'standard': adm.standard or '—',
                        'parent_phone': student.parent_phone or '—',
                        'student_phone': student.student_phone or '—',
                        'session_pending_amount': student_session_pending_with_extra,
                        'tuition_pending_amount': student_session_pending,
                        'extra_pending_amount': adm_ex_pend,
                        'extra_items_summary': adm_extra_items_summary,
                        'previous_dues_pending': other_sessions_total,
                        'other_sessions_dues': other_sessions_dues,
                        'overall_pending_amount': student_overall_pending,
                        'whatsapp_url': None,
                    })

            # If student has prior carried-over dues, add previous dues records so they are never lost
            for pd in prev_dues_list:
                pd_bal = max(MONEY_ZERO, pd.outstanding_amount - pd.collected_amount)
                if pd_bal > MONEY_ZERO:
                    pd_date = (timezone.localtime(pd.created_at).date() if timezone.is_aware(pd.created_at) else pd.created_at.date()) if pd.created_at else None
                    days_od = max(1, (today - pd_date).days if pd_date else 1)
                    orig_session_name = pd.original_session.name if pd.original_session else 'Prior'
                    raw_dues.append({
                        'id': f"prev_{pd.id}",
                        'installment_id': f"prev_{pd.id}",
                        'previous_due_id': pd.id,
                        'installment_no': 0,
                        'due_type': 'PREVIOUS_DUE',
                        'due_type_label': 'Prior Dues',
                        'collect_scope': 'PREVIOUS_DUE',
                        'label': f"Prior Dues ({orig_session_name})",
                        'due_date': pd_date,
                        'due_date_iso': pd_date.strftime('%Y-%m-%d') if pd_date else '',
                        'due_date_str': pd_date.strftime('%Y-%m-%d') if pd_date else '',
                        'due_date_formatted': f"Prior ({orig_session_name})",
                        'amount_due': pd.outstanding_amount,
                        'amount_paid': pd.collected_amount,
                        'balance_remaining': pd_bal,
                        'status': 'OVERDUE',
                        'days_overdue': days_od,
                        'admission_id': adm.id,
                        'branch_id': adm.branch_id,
                        'branch_name': adm.branch.name if adm.branch else '—',
                        'branch_phone': adm.branch.phone if adm.branch else '',
                        'session_id': adm.session_id,
                        'session_name': adm.session.name if adm.session else '—',
                        'student_id': student.id,
                        'student_name': student.full_name,
                        'student_code': student.student_code,
                        'roll_number': adm.roll_number or '—',
                        'standard': adm.standard or '—',
                        'parent_phone': student.parent_phone or '—',
                        'student_phone': student.student_phone or '—',
                        'session_pending_amount': student_session_pending_with_extra,
                        'tuition_pending_amount': student_session_pending,
                        'extra_pending_amount': adm_ex_pend,
                        'extra_items_summary': adm_extra_items_summary,
                        'previous_dues_pending': other_sessions_total or pd_bal,
                        'other_sessions_dues': other_sessions_dues,
                        'overall_pending_amount': student_overall_pending,
                        'whatsapp_url': None,
                    })

            # Pending Extra Charges & Add-ons for this admission / latest session
            for ch in adm_ex_charges:
                ch_amt = ch.amount or MONEY_ZERO
                ch_paid = ch.paid_amount or MONEY_ZERO
                ch_bal = max(MONEY_ZERO, ch_amt - ch_paid)
                if ch_bal <= MONEY_ZERO:
                    continue
                ch_dt = ch.charge_date or ch.created_at
                ch_date = (timezone.localtime(ch_dt).date() if timezone.is_aware(ch_dt) else ch_dt.date()) if ch_dt else today
                days_od = max(0, (today - ch_date).days) if ch_date and today > ch_date else 0
                if ch_date and today > ch_date:
                    ch_status = 'OVERDUE'
                elif ch_paid > MONEY_ZERO and ch_paid < ch_amt:
                    ch_status = 'PARTIAL'
                elif ch_date == today:
                    ch_status = 'DUE'
                else:
                    ch_status = 'UPCOMING'
                ex_label = _format_extra_charge_label(ch)
                raw_dues.append({
                    'id': f"ex_{ch.id}",
                    'installment_id': f"ex_{ch.id}",
                    'extra_charge_id': ch.id,
                    'installment_no': 0,
                    'due_type': 'EXTRA_CHARGE',
                    'due_type_label': 'Extra Add-on',
                    'collect_scope': 'EXTRA_CHARGE',
                    'label': f"Extra: {ex_label}",
                    'due_date': ch_date,
                    'due_date_iso': ch_date.strftime('%Y-%m-%d') if ch_date else '',
                    'due_date_str': ch_date.strftime('%Y-%m-%d') if ch_date else '',
                    'due_date_formatted': ch_date.strftime('%d %b %Y') if ch_date else '—',
                    'amount_due': ch_amt,
                    'amount_paid': ch_paid,
                    'balance_remaining': ch_bal,
                    'status': ch_status,
                    'days_overdue': days_od,
                    'admission_id': adm.id,
                    'branch_id': ch.branch_id or adm.branch_id,
                    'branch_name': ch.branch.name if ch.branch else (adm.branch.name if adm.branch else '—'),
                    'branch_phone': adm.branch.phone if adm.branch else '',
                    'session_id': ch.session_id or adm.session_id,
                    'session_name': ch.session.name if ch.session else (adm.session.name if adm.session else '—'),
                    'student_id': student.id,
                    'student_name': student.full_name,
                    'student_code': student.student_code,
                    'roll_number': adm.roll_number or '—',
                    'standard': adm.standard or '—',
                    'parent_phone': student.parent_phone or '—',
                    'student_phone': student.student_phone or '—',
                    'session_pending_amount': student_session_pending_with_extra,
                    'tuition_pending_amount': student_session_pending,
                    'extra_pending_amount': adm_ex_pend,
                    'extra_items_summary': adm_extra_items_summary or ex_label,
                    'previous_dues_pending': other_sessions_total,
                    'other_sessions_dues': other_sessions_dues,
                    'overall_pending_amount': student_overall_pending,
                    'whatsapp_url': None,
                })

        # Fallback for any pending unassigned Extra Charge on a student with no active admission matching adm_query
        if standard_filter in (None, 'ALL'):
            orphan_qs = StudentExtraCharge.objects.filter(
                amount__gt=F('paid_amount')
            ).exclude(id__in=visited_ex_ids).filter(
                Q(admission__isnull=True) | Q(admission__is_active=True)
            ).select_related('student', 'branch', 'session', 'category', 'admission')
            if branch_filter and branch_filter != 'ALL':
                orphan_qs = orphan_qs.filter(branch_id=branch_filter)
            if session_filter and session_filter != 'ALL':
                orphan_qs = orphan_qs.filter(session_id=session_filter)
            for ch in orphan_qs:
                ch_amt = ch.amount or MONEY_ZERO
                ch_paid = ch.paid_amount or MONEY_ZERO
                ch_bal = max(MONEY_ZERO, ch_amt - ch_paid)
                if ch_bal <= MONEY_ZERO:
                    continue
                st = ch.student
                adm = ch.admission
                ch_dt = ch.charge_date or ch.created_at
                ch_date = (timezone.localtime(ch_dt).date() if timezone.is_aware(ch_dt) else ch_dt.date()) if ch_dt else today
                days_od = max(0, (today - ch_date).days) if ch_date and today > ch_date else 0
                if ch_date and today > ch_date:
                    ch_status = 'OVERDUE'
                elif ch_paid > MONEY_ZERO and ch_paid < ch_amt:
                    ch_status = 'PARTIAL'
                elif ch_date == today:
                    ch_status = 'DUE'
                else:
                    ch_status = 'UPCOMING'
                ex_label = _format_extra_charge_label(ch)
                raw_dues.append({
                    'id': f"ex_{ch.id}",
                    'installment_id': f"ex_{ch.id}",
                    'extra_charge_id': ch.id,
                    'installment_no': 0,
                    'due_type': 'EXTRA_CHARGE',
                    'due_type_label': 'Extra Add-on',
                    'collect_scope': 'EXTRA_CHARGE',
                    'label': f"Extra: {ex_label}",
                    'due_date': ch_date,
                    'due_date_iso': ch_date.strftime('%Y-%m-%d') if ch_date else '',
                    'due_date_str': ch_date.strftime('%Y-%m-%d') if ch_date else '',
                    'due_date_formatted': ch_date.strftime('%d %b %Y') if ch_date else '—',
                    'amount_due': ch_amt,
                    'amount_paid': ch_paid,
                    'balance_remaining': ch_bal,
                    'status': ch_status,
                    'days_overdue': days_od,
                    'admission_id': adm.id if adm else '',
                    'branch_id': ch.branch_id or (adm.branch_id if adm else None),
                    'branch_name': ch.branch.name if ch.branch else (adm.branch.name if adm and adm.branch else '—'),
                    'branch_phone': adm.branch.phone if adm and adm.branch else '',
                    'session_id': ch.session_id or (adm.session_id if adm else None),
                    'session_name': ch.session.name if ch.session else (adm.session.name if adm and adm.session else '—'),
                    'student_id': st.id,
                    'student_name': st.full_name,
                    'student_code': st.student_code,
                    'roll_number': adm.roll_number if adm and adm.roll_number else '—',
                    'standard': adm.standard if adm and adm.standard else 'General',
                    'parent_phone': st.parent_phone or '—',
                    'student_phone': st.student_phone or '—',
                    'session_pending_amount': ch_bal,
                    'tuition_pending_amount': MONEY_ZERO,
                    'extra_pending_amount': ch_bal,
                    'extra_items_summary': ex_label,
                    'previous_dues_pending': MONEY_ZERO,
                    'other_sessions_dues': [],
                    'overall_pending_amount': ch_bal,
                    'whatsapp_url': None,
                })

        safe_cache_set(dues_cache_key, (raw_dues, None), TTL_DUES)

    # 4. Head-Scoped Subset + Optional Student-Wise Consolidation + Dynamic KPIs
    if due_head == 'TUITION':
        head_dues = [d for d in raw_dues if d.get('due_type') != 'EXTRA_CHARGE']
    elif due_head == 'EXTRA':
        head_dues = [d for d in raw_dues if d.get('due_type') == 'EXTRA_CHARGE']
    else:
        head_dues = list(raw_dues)

    if view_mode == 'COMBINED':
        grouped = {}
        for d in head_dues:
            g_key = (str(d.get('student_id')), str(d.get('admission_id') or ''))
            grouped.setdefault(g_key, []).append(d)

        scoped_dues = []
        status_rank = {'OVERDUE': 4, 'DUE': 3, 'PARTIAL': 2, 'UPCOMING': 1}
        for (st_id, adm_id), grp in grouped.items():
            rep = grp[0]
            tot_due = sum((x['amount_due'] for x in grp), MONEY_ZERO)
            tot_paid = sum((x['amount_paid'] for x in grp), MONEY_ZERO)
            tot_bal = sum((x['balance_remaining'] for x in grp), MONEY_ZERO)

            tui_bal = sum((x['balance_remaining'] for x in grp if x.get('due_type') == 'TUITION'), MONEY_ZERO)
            prev_bal = sum((x['balance_remaining'] for x in grp if x.get('due_type') == 'PREVIOUS_DUE'), MONEY_ZERO)
            ext_bal = sum((x['balance_remaining'] for x in grp if x.get('due_type') == 'EXTRA_CHARGE'), MONEY_ZERO)

            dates = [x['due_date'] for x in grp if x.get('due_date')]
            min_date = min(dates) if dates else None
            max_od = max((int(x.get('days_overdue') or 0) for x in grp), default=0)

            best_status = max(grp, key=lambda x: status_rank.get(x.get('status'), 0)).get('status', 'DUE')
            if tui_bal > MONEY_ZERO and ext_bal > MONEY_ZERO:
                comb_type = 'COMBINED'
                comb_type_label = 'Combined (Tuition + Extra)'
            elif prev_bal > MONEY_ZERO and (tui_bal > MONEY_ZERO or ext_bal > MONEY_ZERO):
                comb_type = 'COMBINED'
                comb_type_label = 'Combined (+ Prior Dues)'
            elif ext_bal > MONEY_ZERO:
                comb_type = 'EXTRA_CHARGE'
                comb_type_label = 'Extra Add-ons'
            elif prev_bal > MONEY_ZERO:
                comb_type = 'PREVIOUS_DUE'
                comb_type_label = 'Prior Dues'
            else:
                comb_type = 'TUITION'
                comb_type_label = 'Tuition Fee'

            if due_head == 'TUITION':
                c_scope = 'PREVIOUS_DUE' if (prev_bal > MONEY_ZERO and tui_bal <= MONEY_ZERO) else 'TUITION'
            elif due_head == 'EXTRA':
                c_scope = 'EXTRA_CHARGE'
            elif prev_bal > MONEY_ZERO and tui_bal <= MONEY_ZERO and ext_bal <= MONEY_ZERO:
                c_scope = 'PREVIOUS_DUE'
            elif ext_bal > MONEY_ZERO and tui_bal <= MONEY_ZERO and prev_bal <= MONEY_ZERO:
                c_scope = 'EXTRA_CHARGE'
            elif tui_bal > MONEY_ZERO and ext_bal <= MONEY_ZERO and prev_bal <= MONEY_ZERO:
                c_scope = 'TUITION'
            else:
                c_scope = 'COMBINED'

            ex_rows = [x for x in grp if x.get('due_type') == 'EXTRA_CHARGE']
            prev_rows = [x for x in grp if x.get('due_type') == 'PREVIOUS_DUE']

            parts = []
            if tui_bal > MONEY_ZERO:
                parts.append(f"Tuition ₹{tui_bal:,.0f}")
            if ext_bal > MONEY_ZERO:
                parts.append(f"Extra ₹{ext_bal:,.0f}")
            if prev_bal > MONEY_ZERO:
                parts.append(f"Prior ₹{prev_bal:,.0f}")
            lbl_str = " + ".join(parts) if parts else rep.get('label', 'Fee Balance')
            if len(grp) > 1:
                lbl_str = f"{len(grp)} Items ({lbl_str})"

            scoped_dues.append({
                'id': f"comb_{st_id}_{adm_id}",
                'installment_id': rep.get('installment_id') if len(grp) == 1 and rep.get('due_type') == 'TUITION' else f"comb_{st_id}_{adm_id}",
                'extra_charge_id': ex_rows[0].get('extra_charge_id') if (c_scope == 'EXTRA_CHARGE' and len(ex_rows) == 1) else None,
                'previous_due_id': prev_rows[0].get('previous_due_id') if (c_scope == 'PREVIOUS_DUE' and len(prev_rows) == 1) else None,
                'installment_no': 0,
                'due_type': comb_type,
                'due_type_label': comb_type_label,
                'collect_scope': c_scope,
                'can_edit_due_date': (len(grp) == 1 and rep.get('due_type') == 'TUITION'),
                'items_count': len(grp),
                'tuition_part_balance': tui_bal,
                'extra_part_balance': ext_bal,
                'prior_part_balance': prev_bal,
                'label': lbl_str,
                'due_date': min_date,
                'due_date_iso': min_date.strftime('%Y-%m-%d') if min_date else '',
                'due_date_str': min_date.strftime('%Y-%m-%d') if min_date else '',
                'due_date_formatted': min_date.strftime('%d %b %Y') if min_date else rep.get('due_date_formatted', '—'),
                'amount_due': tot_due,
                'amount_paid': tot_paid,
                'balance_remaining': tot_bal,
                'status': best_status,
                'days_overdue': max_od,
                'admission_id': rep.get('admission_id'),
                'branch_id': rep.get('branch_id'),
                'branch_name': rep.get('branch_name'),
                'branch_phone': rep.get('branch_phone'),
                'session_id': rep.get('session_id'),
                'session_name': rep.get('session_name'),
                'student_id': rep.get('student_id'),
                'student_name': rep.get('student_name'),
                'student_code': rep.get('student_code'),
                'roll_number': rep.get('roll_number'),
                'standard': rep.get('standard'),
                'parent_phone': rep.get('parent_phone'),
                'student_phone': rep.get('student_phone'),
                'session_pending_amount': rep.get('session_pending_amount'),
                'tuition_pending_amount': rep.get('tuition_pending_amount'),
                'extra_pending_amount': rep.get('extra_pending_amount'),
                'extra_items_summary': rep.get('extra_items_summary', ''),
                'previous_dues_pending': rep.get('previous_dues_pending'),
                'other_sessions_dues': rep.get('other_sessions_dues'),
                'overall_pending_amount': rep.get('overall_pending_amount'),
                'whatsapp_url': None,
            })
    else:
        scoped_dues = list(head_dues)

    overdue_list = [d for d in scoped_dues if d['status'] == 'OVERDUE']
    due_today_list = [d for d in scoped_dues if d['status'] == 'DUE']
    partial_list = [d for d in scoped_dues if d['status'] == 'PARTIAL']
    upcoming_list = [d for d in scoped_dues if d['status'] == 'UPCOMING']

    kpis = {
        'total_pending_amount': sum((d['balance_remaining'] for d in scoped_dues), MONEY_ZERO),
        'tuition_pending_amount': sum((d['balance_remaining'] for d in raw_dues if d.get('due_type') != 'EXTRA_CHARGE'), MONEY_ZERO),
        'extra_pending_amount': sum((d['balance_remaining'] for d in raw_dues if d.get('due_type') == 'EXTRA_CHARGE'), MONEY_ZERO),
        'total_overdue_amount': sum((d['balance_remaining'] for d in overdue_list), MONEY_ZERO),
        'overdue_count': len({d['student_id'] for d in overdue_list}),
        'total_due_today_amount': sum((d['balance_remaining'] for d in due_today_list), MONEY_ZERO),
        'due_today_count': len({d['student_id'] for d in due_today_list}),
        'partial_count': len({d['student_id'] for d in partial_list}),
        'upcoming_count': len({d['student_id'] for d in upcoming_list}),
        'total_accounts': len({d['student_id'] for d in scoped_dues}),
        'total_rows': len(scoped_dues),
    }

    # 5. Filter Pipeline
    filtered_dues = list(scoped_dues)

    # Status Filter
    if status_filter != 'ALL':
        if status_filter == 'OVERDUE':
            filtered_dues = [d for d in filtered_dues if d['status'] == 'OVERDUE' or (d['due_date'] and d['due_date'] < today)]
        elif status_filter == 'DUE':
            filtered_dues = [d for d in filtered_dues if d['status'] == 'DUE' or d['due_date'] == today]
        elif status_filter == 'PARTIAL':
            filtered_dues = [d for d in filtered_dues if d['status'] == 'PARTIAL' or (d['amount_paid'] > 0 and d['amount_paid'] < d['amount_due'])]
        elif status_filter == 'UPCOMING':
            filtered_dues = [d for d in filtered_dues if d['status'] == 'UPCOMING']
        else:
            filtered_dues = [d for d in filtered_dues if d['status'] == status_filter]

    # Date Range Preset Filter
    if date_preset == 'OVERDUE':
        filtered_dues = [d for d in filtered_dues if d['due_date'] and d['due_date'] < today]
    elif date_preset == 'TODAY':
        filtered_dues = [d for d in filtered_dues if d['due_date'] and d['due_date'] == today]
    elif date_preset == 'THIS_WEEK':
        week_start = today - timedelta(days=today.weekday())
        week_end = week_start + timedelta(days=6)
        filtered_dues = [d for d in filtered_dues if d['due_date'] and week_start <= d['due_date'] <= week_end]
    elif date_preset == 'THIS_MONTH':
        month_start = today.replace(day=1)
        next_m = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end = next_m - timedelta(days=1)
        filtered_dues = [d for d in filtered_dues if d['due_date'] and month_start <= d['due_date'] <= month_end]
    elif date_preset == 'CUSTOM':
        if start_date_str:
            try:
                sd = datetime.strptime(start_date_str, '%Y-%m-%d').date()
                filtered_dues = [d for d in filtered_dues if d['due_date'] and d['due_date'] >= sd]
            except Exception:
                pass
        if end_date_str:
            try:
                ed = datetime.strptime(end_date_str, '%Y-%m-%d').date()
                filtered_dues = [d for d in filtered_dues if d['due_date'] and d['due_date'] <= ed]
            except Exception:
                pass

    # Search Query Filter (Multi-token)
    if search_query:
        tokens = search_query.lower().split()
        def matches_search(item):
            target = " ".join([
                item.get('student_name', ''), item.get('roll_number', ''), item.get('student_code', ''),
                item.get('standard', ''), item.get('parent_phone', ''), item.get('branch_name', ''),
                item.get('session_name', ''), item.get('label', ''), item.get('due_type_label', ''),
                item.get('extra_items_summary', '')
            ]).lower()
            return all(tok in target for tok in tokens)
        filtered_dues = [d for d in filtered_dues if matches_search(d)]

    # 6. Sorting Pipeline
    def sort_key(d):
        if sort_field == 'studentName':
            return d['student_name'].lower()
        elif sort_field == 'rollNo':
            return d['roll_number'].lower()
        elif sort_field == 'standard':
            return d['standard'].lower()
        elif sort_field == 'branch':
            return d['branch_name'].lower()
        elif sort_field == 'session':
            return d['session_name'].lower()
        elif sort_field == 'feeHead':
            return (d.get('due_type_label') or '').lower()
        elif sort_field == 'dueDate':
            return d['due_date'] or datetime.max.date()
        elif sort_field == 'parentPhone':
            return d['parent_phone']
        elif sort_field == 'amountDue':
            return d['amount_due']
        elif sort_field == 'amountPaid':
            return d['amount_paid']
        elif sort_field == 'balanceRemaining':
            return d['balance_remaining']
        elif sort_field == 'status':
            return d['status']
        return d['due_date'] or datetime.max.date()

    filtered_dues.sort(key=sort_key, reverse=(sort_direction == 'desc'))

    # 7. Check for Export Requests (Excel / PDF)
    if export_type in ('excel', 'pdf'):
        b_obj = Branch.objects.filter(id=branch_filter).first() if branch_filter != 'ALL' else None
        s_obj = AcademicSession.objects.filter(id=session_filter).first() if session_filter != 'ALL' else None
        meta_branch = b_obj.name if b_obj else 'All Branches'
        meta_session = s_obj.name if s_obj else 'All Sessions'

    if export_type in ('excel', 'pdf'):
        if not has_permission(current_user, 'can_export_reports'):
            messages.error(request, "Access Denied: You do not have permission to export pending dues statements.")
            return HttpResponse("Access Denied: You do not have permission to export pending dues statements.", status=403)

    due_head_label_map = {
        'ALL': 'All Fee Heads (Tuition + Extra)',
        'TUITION': 'Tuition & Prior Dues Only',
        'EXTRA': 'Extra Charges & Add-ons Only',
    }
    due_head_label = due_head_label_map.get(due_head, 'All Fee Heads')
    view_mode_label = 'Student-Wise Combined' if view_mode == 'COMBINED' else 'Itemized Register'

    if export_type == 'excel':
        meta = {
            'branch_name': meta_branch,
            'session_name': meta_session,
            'due_head': due_head,
            'due_head_label': due_head_label,
            'view_mode': view_mode,
            'view_mode_label': view_mode_label,
        }
        excel_bytes = export_dues_to_excel(filtered_dues, meta)
        filename = f"Sutawane_Classes_Pending_Dues_{today.strftime('%Y%m%d')}.xlsx"
        response = HttpResponse(excel_bytes, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    elif export_type == 'pdf':
        meta = {
            'institute_name': 'Sutawane Classes',
            'branch_name': meta_branch,
            'session_name': meta_session,
            'due_head': due_head,
            'due_head_label': due_head_label,
            'view_mode': view_mode,
            'view_mode_label': view_mode_label,
        }
        pdf_bytes = export_dues_to_pdf(filtered_dues, meta)
        filename = f"Sutawane_Classes_Pending_Dues_{today.strftime('%Y%m%d')}.pdf"
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    # 8. Pagination
    total_count = len(filtered_dues)
    if page_size >= 10000:
        total_pages = 1
        paginated_dues = filtered_dues
        page_num = 1
    else:
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        page_num = max(1, min(page_num, total_pages))
        start_idx = (page_num - 1) * page_size
        end_idx = start_idx + page_size
        paginated_dues = filtered_dues[start_idx:end_idx]

    # Lazy on-demand WhatsApp link generation ONLY for visible rows on the current page (fast rendering)
    if has_permission(current_user, 'can_send_fee_reminders'):
        for d in paginated_dues:
            if d.get('parent_phone') and d['parent_phone'] != '—' and not d.get('whatsapp_url'):
                branch_obj = Branch.objects.filter(id=d.get('branch_id')).first() if d.get('branch_id') else None
                b_brand = get_branch_branding(branch_obj)
                msg = build_fee_reminder_whatsapp_message(
                    institute_name=b_brand['class_name'],
                    student_name=d['student_name'],
                    student_code=d['student_code'],
                    roll_number=d['roll_number'],
                    standard=d['standard'],
                    current_pending_amount=d.get('session_pending_amount', d['balance_remaining']),
                    previous_dues_pending=d['previous_dues_pending'],
                    overall_pending_amount=d['overall_pending_amount'],
                    next_due_date=d['due_date'].strftime('%d %B %Y') if d['due_date'] else None,
                    branch_name=b_brand['branch_name'] if b_brand['branch_name'] != 'Central Campus' else (d['branch_name'] if d['branch_name'] != '—' else ''),
                    session_name=d['session_name'] if d['session_name'] != '—' else '',
                    helpline=b_brand['phone'] or d.get('branch_phone') or '',
                    other_sessions_dues=d.get('other_sessions_dues'),
                    tuition_pending_amount=d.get('tuition_pending_amount'),
                    extra_pending_amount=d.get('extra_pending_amount'),
                    extra_items_summary=d.get('extra_items_summary', ''),
                )
                d['whatsapp_url'] = generate_whatsapp_url(d['parent_phone'], msg)

    # Available distinct standards for filter
    available_standards = sorted(list(set(
        c.name for c in Course.objects.filter(is_active=True)
    ) | set(d['standard'] for d in raw_dues if d['standard'] != '—')))

    branches = Branch.objects.filter(is_active=True).order_by('name')
    sessions = AcademicSession.objects.filter(isActive=True).order_by('-name')

    has_active_filters = bool(
        search_query or
        status_filter != 'ALL' or
        due_head != 'ALL' or
        view_mode != 'INDIVIDUAL' or
        branch_filter != 'ALL' or
        session_filter != 'ALL' or
        standard_filter != 'ALL' or
        date_preset != 'ALL' or
        start_date_str or
        end_date_str
    )

    context = {
        'dues': paginated_dues,
        'total_filtered_count': total_count,
        'kpis': kpis,
        'available_standards': available_standards,
        'branches': branches,
        'sessions': sessions,
        'selected_session': AcademicSession.objects.filter(id=session_filter).first() if session_filter != 'ALL' else None,
        'has_active_filters': has_active_filters,
        'filters': {
            'q': search_query,
            'status': status_filter,
            'due_head': due_head,
            'view_mode': view_mode,
            'branch_id': branch_filter,
            'session_id': session_filter,
            'standard': standard_filter,
            'date_preset': date_preset,
            'start_date': start_date_str,
            'end_date': end_date_str,
            'sort': sort_field,
            'direction': sort_direction,
            'page_size': page_size,
            'page': page_num,
        },
        'pagination': {
            'page': page_num,
            'total_pages': total_pages,
            'has_prev': page_num > 1,
            'has_next': page_num < total_pages,
            'prev_page': page_num - 1,
            'next_page': page_num + 1,
            'start_index': start_idx,
        }
    }

    # HTMX Partial swap support
    if request.headers.get('HX-Request') and request.GET.get('table_only') == '1':
        return render(request, 'includes/dues_table_partial.html', context)

    return render(request, 'dues.html', context)

def expenses_list_view(request):
    """
    Branch Expense & Overheads Management.
    Matches React ExpensesPage.tsx with 5 KPI summary cards, category pills strip,
    multi-token search, filter pipeline, file attachment upload & viewing,
    Excel/PDF exports, and full CRUD modals with zero page-reloads via HTMX.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_view_expenses'):
        messages.error(request, "Access Denied: You do not have permission to access Expenses.")
        return redirect('dashboard')

    # 1. Handle POST Actions (Create, Update, Delete Expense Voucher, Create Category)
    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'create':
            if not has_permission(current_user, 'can_add_expenses'):
                messages.error(request, "Access Denied: You do not have permission to record new expenses.")
                return redirect('expenses_list')
            description = request.POST.get('description', '').strip()
            amount_str = request.POST.get('amount', '0').strip()
            try:
                amount_val = parse_non_negative_money(amount_str, allow_blank=False)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('expenses_list')

            category_id = request.POST.get('category_id')
            new_category_name = request.POST.get('new_category_name', '').strip()

            # Resolve Category (auto-create new category if typed on-the-fly)
            if new_category_name or category_id == '__NEW__':
                cat_name_to_use = new_category_name or "General"
                cat, _ = ExpenseCategory.objects.get_or_create(
                    name__iexact=cat_name_to_use,
                    defaults={'name': cat_name_to_use, 'is_active': True, 'sort_order': 99}
                )
            elif category_id:
                cat = get_object_or_404(ExpenseCategory, id=category_id)
            else:
                cat = ExpenseCategory.objects.first()

            # Resolve Branch (strictly enforce assigned branch for Branch Managers)
            if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
                branch = Branch.objects.filter(id=current_user.branch_id, is_active=True).first()
            else:
                branch_id = request.POST.get('branch_id')
                if branch_id and branch_id != 'ALL':
                    branch = get_object_or_404(Branch, id=branch_id)
                else:
                    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
                    branch = scope_b or Branch.objects.filter(is_active=True).first()

            payment_mode = request.POST.get('payment_mode', 'UPI').strip().upper()
            if payment_mode not in VALID_PAYMENT_MODES:
                payment_mode = 'UPI'
            vendor = (request.POST.get('vendor', '').strip()[:200]) or None
            reference_number = (request.POST.get('reference_number', '').strip()[:100]) or None

            # Expense Date
            exp_date_str = request.POST.get('expense_date', '').strip()
            try:
                exp_dt = parse_form_date(exp_date_str, default=timezone.now())
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('expenses_list')

            # Validate attachment BEFORE creating expense so invalid files never create orphan records
            att_file = request.FILES.get('attachment')
            att_url = None
            att_orig_name = None
            att_size = 0
            att_mime = 'application/octet-stream'
            if att_file:
                try:
                    att_url, att_orig_name = _save_validated_document_upload(
                        att_file,
                        subdir='attachments',
                        filename_prefix='bill',
                        allowed_exts=ALLOWED_ATTACHMENT_EXTS,
                        max_bytes=10 * 1024 * 1024,
                    )
                    att_size = att_file.size
                    att_mime = att_file.content_type or 'application/octet-stream'
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('expenses_list')

            expense = Expense.objects.create(
                branch=branch,
                category=cat,
                amount=amount_val,
                expense_date=exp_dt,
                description=description,
                payment_mode=payment_mode,
                vendor=vendor,
                reference_number=reference_number,
                created_by=current_user,
            )

            if att_url:
                ExpenseAttachment.objects.create(
                    expense=expense,
                    file_name=att_orig_name,
                    file_path=att_url,
                    file_size=att_size,
                    mime_type=att_mime,
                )

            messages.success(request, f"Expense voucher for '₹{amount_val:,.0f}' ({cat.name}) recorded successfully!")
            return redirect('expenses_list')

        elif action == 'update':
            if not has_permission(current_user, 'can_add_expenses'):
                messages.error(request, "Access Denied: You do not have permission to update expense entries.")
                return redirect('expenses_list')
            expense_id = request.POST.get('expense_id')
            expense = get_object_or_404(Expense, id=expense_id)
            if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
                if expense.branch_id != current_user.branch_id:
                    messages.error(request, "Access Denied: You cannot modify expense vouchers outside your assigned branch.")
                    return redirect('expenses_list')

            description = request.POST.get('description', '').strip()
            amount_str = request.POST.get('amount', '0').strip()
            try:
                expense.amount = parse_non_negative_money(amount_str, allow_blank=False)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('expenses_list')

            category_id = request.POST.get('category_id')
            new_category_name = request.POST.get('new_category_name', '').strip()
            if new_category_name or category_id == '__NEW__':
                cat_name_to_use = new_category_name or "General"
                cat, _ = ExpenseCategory.objects.get_or_create(
                    name__iexact=cat_name_to_use,
                    defaults={'name': cat_name_to_use, 'is_active': True, 'sort_order': 99}
                )
                expense.category = cat
            elif category_id:
                expense.category = get_object_or_404(ExpenseCategory, id=category_id)

            if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
                expense.branch_id = current_user.branch_id
            else:
                branch_id = request.POST.get('branch_id')
                if branch_id and branch_id != 'ALL':
                    expense.branch = get_object_or_404(Branch, id=branch_id)

            expense.description = description
            upd_mode = request.POST.get('payment_mode', 'UPI').strip().upper()
            expense.payment_mode = upd_mode if upd_mode in VALID_PAYMENT_MODES else 'UPI'
            expense.vendor = (request.POST.get('vendor', '').strip()[:200]) or None
            expense.reference_number = (request.POST.get('reference_number', '').strip()[:100]) or None

            exp_date_str = request.POST.get('expense_date', '').strip()
            if exp_date_str:
                try:
                    expense.expense_date = parse_form_date(exp_date_str)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('expenses_list')

            # Validate and handle new attachment upload if provided before mutating expense
            att_file = request.FILES.get('attachment')
            att_url = None
            att_orig_name = None
            if att_file:
                try:
                    att_url, att_orig_name = _save_validated_document_upload(
                        att_file,
                        subdir='attachments',
                        filename_prefix='bill',
                        allowed_exts=ALLOWED_ATTACHMENT_EXTS,
                        max_bytes=10 * 1024 * 1024,
                    )
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('expenses_list')

            expense.updated_by = current_user
            expense.save()

            if att_url:
                ExpenseAttachment.objects.create(
                    expense=expense,
                    file_name=att_orig_name,
                    file_path=att_url,
                    file_size=att_file.size,
                    mime_type=att_file.content_type or 'application/octet-stream',
                )

            messages.success(request, f"Expense voucher updated successfully.")
            return redirect('expenses_list')

        elif action == 'delete':
            if not has_permission(current_user, 'can_delete_expenses'):
                messages.error(request, "Access Denied: You do not have permission to delete expense entries.")
                return redirect('expenses_list')
            expense_id = request.POST.get('expense_id')
            expense = get_object_or_404(Expense, id=expense_id)
            if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
                if expense.branch_id != current_user.branch_id:
                    messages.error(request, "Access Denied: You cannot delete expense vouchers outside your assigned branch.")
                    return redirect('expenses_list')
            desc = expense.description
            amt = expense.amount

            # Clean up physical files on disk safely
            att_urls = [att.file_path for att in expense.attachments.all() if att.file_path]
            expense.delete()
            for att_url in att_urls:
                _delete_media_file_by_url(att_url, defer_commit=False)
            messages.success(request, f"Expense voucher '{desc}' (₹{amt:,.0f}) permanently deleted.")
            return redirect('expenses_list')

        elif action == 'create_category':
            is_ajax = (
                request.headers.get('x-requested-with') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '') or
                request.content_type == 'application/json'
            )
            if not has_permission(current_user, 'can_add_expenses'):
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to manage expense categories.'}, status=403)
                messages.error(request, 'Access Denied: You do not have permission to manage expense categories.')
                return redirect('expenses_list')
            cat_name = request.POST.get('category_name', '').strip()
            if not cat_name:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Category name cannot be empty.'}, status=400)
                messages.error(request, 'Category name cannot be empty.')
                return redirect('expenses_list')

            existing = ExpenseCategory.objects.filter(name__iexact=cat_name).first()
            if existing:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': f"Category '{existing.name}' already exists."}, status=400)
                messages.warning(request, f"Category '{existing.name}' already exists.")
                return redirect('expenses_list')

            cat = ExpenseCategory.objects.create(
                name=cat_name,
                is_active=True,
                sort_order=ExpenseCategory.objects.count() + 1
            )
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': f"Category '{cat.name}' created successfully.",
                    'category': {
                        'id': str(cat.id),
                        'name': cat.name,
                        'expense_count': 0,
                        'expense_total': 0.0,
                        'is_active': cat.is_active,
                    }
                })
            messages.success(request, f"Category '{cat.name}' created successfully.")
            return redirect('expenses_list')

        elif action == 'update_category':
            category_id = request.POST.get('category_id')
            cat_name = request.POST.get('category_name', '').strip()
            is_ajax = (
                request.headers.get('x-requested-with') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '') or
                request.content_type == 'application/json'
            )
            if not has_permission(current_user, 'can_add_expenses'):
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to update expense categories.'}, status=403)
                messages.error(request, 'Access Denied: You do not have permission to update expense categories.')
                return redirect('expenses_list')

            if not category_id:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Category ID is required.'}, status=400)
                messages.error(request, 'Category ID is required.')
                return redirect('expenses_list')

            if not cat_name:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Category name cannot be empty.'}, status=400)
                messages.error(request, 'Category name cannot be empty.')
                return redirect('expenses_list')

            cat = get_object_or_404(ExpenseCategory, id=category_id)

            existing = ExpenseCategory.objects.filter(name__iexact=cat_name).exclude(id=category_id).first()
            if existing:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': f"Another category named '{existing.name}' already exists."}, status=400)
                messages.error(request, f"Another category named '{existing.name}' already exists.")
                return redirect('expenses_list')

            old_name = cat.name
            cat.name = cat_name
            cat.save()

            exp_count = cat.expenses.count()
            exp_total = sum((e.amount for e in cat.expenses.all()), Decimal('0.00'))

            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': f"Category updated to '{cat.name}' successfully. (Updated across {exp_count} voucher(s))",
                    'category': {
                        'id': str(cat.id),
                        'name': cat.name,
                        'expense_count': exp_count,
                        'expense_total': float(exp_total),
                        'is_active': cat.is_active,
                    }
                })
            messages.success(request, f"Category '{old_name}' updated to '{cat.name}' successfully.")
            return redirect('expenses_list')

        elif action == 'delete_category':
            category_id = request.POST.get('category_id')
            is_ajax = (
                request.headers.get('x-requested-with') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '') or
                request.content_type == 'application/json'
            )
            if not has_permission(current_user, 'can_delete_expenses'):
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to delete expense categories.'}, status=403)
                messages.error(request, 'Access Denied: You do not have permission to delete expense categories.')
                return redirect('expenses_list')

            if not category_id:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Category ID is required.'}, status=400)
                messages.error(request, 'Category ID is required.')
                return redirect('expenses_list')

            cat = get_object_or_404(ExpenseCategory, id=category_id)
            exp_count = cat.expenses.count()

            # Rule requested by user: If anyone records the particular category, they will NOT be able to delete!
            if exp_count > 0:
                exp_total = sum((e.amount for e in cat.expenses.all()), Decimal('0.00'))
                err_msg = (
                    f"Cannot delete category '{cat.name}': It is linked to {exp_count} recorded expense voucher(s) "
                    f"totaling ₹{exp_total:,.0f}. To preserve audit ledgers, categories with existing expenses cannot be deleted. "
                    f"You can update or rename it instead."
                )
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err_msg, 'cannot_delete': True, 'expense_count': exp_count}, status=400)
                messages.error(request, err_msg)
                return redirect('expenses_list')

            cat_name = cat.name
            cat.delete()

            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': f"Category '{cat_name}' permanently deleted.",
                    'deleted_id': category_id,
                })
            messages.success(request, f"Category '{cat_name}' permanently deleted.")
            return redirect('expenses_list')

    # 2. Extract Query Parameters
    search_query = request.GET.get('q', '').strip()
    category_filter = request.GET.get('category_id', 'ALL')
    payment_mode_filter = request.GET.get('payment_mode', 'ALL')
    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
    if current_user and current_user.is_branch_manager and has_permission(current_user, 'restricted_to_assigned_branch'):
        branch_filter = scope_b_id
    else:
        branch_filter = request.GET.get('branch_id')
        if branch_filter is None:
            branch_filter = scope_b_id

    date_preset = request.GET.get('date_preset', 'ALL').upper()
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    sort_field = request.GET.get('sort', 'expenseDate')
    sort_direction = request.GET.get('direction', 'desc').lower()
    try:
        page_size = int(request.GET.get('page_size', 25))
        if page_size < 1 or page_size > 500:
            page_size = 25
    except (TypeError, ValueError):
        page_size = 25
    try:
        page_num = int(request.GET.get('page', 1))
        if page_num < 1:
            page_num = 1
    except (TypeError, ValueError):
        page_num = 1
    export_type = request.GET.get('export', '').lower()

    # 3. Base Queryset
    qs = Expense.objects.select_related('branch', 'category', 'created_by', 'updated_by').prefetch_related('attachments').all()

    # In-page Branch filter
    if branch_filter and branch_filter != 'ALL':
        qs = qs.filter(branch_id=branch_filter)

    # Session date range filter for expenses
    if scope_s_id and scope_s_id != 'ALL' and scope_s:
        if scope_s.start_date and scope_s.end_date:
            qs = qs.filter(expense_date__range=[scope_s.start_date, scope_s.end_date])

    # Category filter
    if category_filter and category_filter != 'ALL':
        qs = qs.filter(Q(category_id=category_filter) | Q(category__name__iexact=category_filter))

    # Payment mode filter
    if payment_mode_filter and payment_mode_filter != 'ALL':
        qs = qs.filter(payment_mode=payment_mode_filter)

    # Date Range Preset Filter
    today = timezone.localtime().date()
    if date_preset == 'TODAY':
        qs = qs.filter(expense_date__date=today)
    elif date_preset == 'YESTERDAY':
        yesterday = today - timedelta(days=1)
        qs = qs.filter(expense_date__date=yesterday)
    elif date_preset == 'THIS_WEEK':
        week_start = today - timedelta(days=today.weekday())
        week_end = week_start + timedelta(days=6)
        qs = qs.filter(expense_date__date__range=[week_start, week_end])
    elif date_preset == 'THIS_MONTH':
        month_start = today.replace(day=1)
        next_m = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end = next_m - timedelta(days=1)
        qs = qs.filter(expense_date__date__range=[month_start, month_end])
    elif date_preset == 'LAST_MONTH':
        first_this_m = today.replace(day=1)
        last_m_end = first_this_m - timedelta(days=1)
        last_m_start = last_m_end.replace(day=1)
        qs = qs.filter(expense_date__date__range=[last_m_start, last_m_end])
    elif date_preset == 'THIS_YEAR':
        year_start = today.replace(month=1, day=1)
        year_end = today.replace(month=12, day=31)
        qs = qs.filter(expense_date__date__range=[year_start, year_end])
    elif date_preset == 'CUSTOM':
        if start_date_str:
            qs = qs.filter(expense_date__date__gte=start_date_str)
        if end_date_str:
            qs = qs.filter(expense_date__date__lte=end_date_str)

    # Multi-token Search across description, vendor, ref no, category name, branch name, payment mode, recorded by
    if search_query:
        tokens = search_query.split()
        for token in tokens:
            qs = qs.filter(
                Q(description__icontains=token) |
                Q(vendor__icontains=token) |
                Q(reference_number__icontains=token) |
                Q(category__name__icontains=token) |
                Q(branch__name__icontains=token) |
                Q(payment_mode__icontains=token) |
                Q(created_by__name__icontains=token) |
                Q(created_by__username__icontains=token)
            )

    # 4. Serialize to list of dictionaries for sorting and metrics
    raw_expenses = []
    for exp in qs:
        atts = list(exp.attachments.all())
        first_att = atts[0] if atts else None
        exp_dt = timezone.localtime(exp.expense_date) if exp.expense_date else None
        rec_by = exp.created_by_display
        rec_role = exp.created_by_role_display
        upd_by = exp.updated_by_display

        raw_expenses.append({
            'id': exp.id,
            'expense_date': exp_dt,
            'expense_date_iso': exp_dt.strftime('%Y-%m-%d') if exp_dt else '',
            'expense_date_formatted': exp_dt.strftime('%d %b %Y') if exp_dt else '—',
            'category_id': exp.category_id,
            'category_name': exp.category.name if exp.category else 'General',
            'description': exp.description,
            'branch_id': exp.branch_id,
            'branch_name': exp.branch.name if exp.branch else '—',
            'vendor': exp.vendor or '',
            'payment_mode': exp.payment_mode,
            'reference_number': exp.reference_number or '',
            'recorded_by': rec_by,
            'recorded_by_role': rec_role,
            'created_by_display': rec_by,
            'created_by_role_display': rec_role,
            'updated_by': exp.updated_by,
            'updated_by_display': upd_by,
            'amount': exp.amount,
            'has_attachment': bool(first_att),
            'attachment_file_name': first_att.file_name if first_att else '',
            'attachment_file_path': first_att.file_path if first_att else '',
            'attachment_mime_type': first_att.mime_type if first_att else '',
        })

    # 5. Sorting
    reverse_sort = (sort_direction == 'desc')
    if sort_field == 'expenseDate':
        raw_expenses.sort(key=lambda x: x['expense_date'] or timezone.now(), reverse=reverse_sort)
    elif sort_field == 'category':
        raw_expenses.sort(key=lambda x: x['category_name'].lower(), reverse=reverse_sort)
    elif sort_field == 'description':
        raw_expenses.sort(key=lambda x: x['description'].lower(), reverse=reverse_sort)
    elif sort_field == 'branch':
        raw_expenses.sort(key=lambda x: x['branch_name'].lower(), reverse=reverse_sort)
    elif sort_field == 'vendor':
        raw_expenses.sort(key=lambda x: x['vendor'].lower(), reverse=reverse_sort)
    elif sort_field == 'paymentMode':
        raw_expenses.sort(key=lambda x: x['payment_mode'], reverse=reverse_sort)
    elif sort_field == 'referenceNumber':
        raw_expenses.sort(key=lambda x: x['reference_number'].lower(), reverse=reverse_sort)
    elif sort_field == 'amount':
        raw_expenses.sort(key=lambda x: x['amount'], reverse=reverse_sort)
    elif sort_field == 'recordedBy':
        raw_expenses.sort(key=lambda x: (x.get('recorded_by') or '').lower(), reverse=reverse_sort)
    else:
        raw_expenses.sort(key=lambda x: x['expense_date'] or timezone.now(), reverse=True)

    # 6. Global KPI Summary Calculations
    total_count = len(raw_expenses)
    total_amount = sum(e['amount'] for e in raw_expenses)
    upi_total = sum(e['amount'] for e in raw_expenses if e['payment_mode'] == 'UPI')
    cash_total = sum(e['amount'] for e in raw_expenses if e['payment_mode'] == 'CASH')
    bank_total = sum(e['amount'] for e in raw_expenses if e['payment_mode'] in ['BANK_TRANSFER', 'CHEQUE'])

    # Category Breakdown
    cat_map = {}
    for e in raw_expenses:
        c_name = e['category_name']
        c_id = e['category_id']
        if c_name not in cat_map:
            cat_map[c_name] = {'id': c_id, 'name': c_name, 'total': MONEY_ZERO, 'count': 0}
        cat_map[c_name]['total'] += e['amount']
        cat_map[c_name]['count'] += 1

    category_breakdown = sorted(cat_map.values(), key=lambda c: c['total'], reverse=True)
    top_category = category_breakdown[0] if category_breakdown else None

    kpis = {
        'total_count': total_count,
        'total_amount': total_amount,
        'top_category': top_category,
        'upi_total': upi_total,
        'cash_bank_total': cash_total + bank_total,
    }

    # 7. Exports (Excel & PDF)
    branch_name_label = 'All Branches'
    if branch_filter and branch_filter != 'ALL':
        b_obj = Branch.objects.filter(id=branch_filter).first()
        if b_obj:
            branch_name_label = b_obj.name

    if export_type in ('excel', 'pdf'):
        if not has_permission(current_user, 'can_export_reports'):
            messages.error(request, "Access Denied: You do not have permission to export expense statements.")
            return HttpResponse("Access Denied: You do not have permission to export expense statements.", status=403)

    if export_type == 'excel':
        xlsx_bytes = export_expenses_to_excel(raw_expenses, {'branch_name': branch_name_label})
        response = HttpResponse(
            xlsx_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        safe_branch = branch_name_label.replace(' ', '_')
        date_str = today.strftime('%Y-%m-%d')
        response['Content-Disposition'] = f'attachment; filename="Expense_Vouchers_{safe_branch}_{date_str}.xlsx"'
        return response

    elif export_type == 'pdf':
        pdf_bytes = export_expenses_to_pdf(raw_expenses, {
            'institute_name': 'Sutawane Classes',
            'branch_name': branch_name_label,
        })
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        safe_branch = branch_name_label.replace(' ', '_')
        date_str = today.strftime('%Y-%m-%d')
        response['Content-Disposition'] = f'attachment; filename="Expense_Vouchers_{safe_branch}_{date_str}.pdf"'
        return response

    # 8. Pagination
    from django.core.paginator import Paginator
    paginator = Paginator(raw_expenses, page_size)
    page_obj = paginator.get_page(page_num)

    has_active_filters = bool(
        search_query or
        (category_filter and category_filter != 'ALL') or
        (payment_mode_filter and payment_mode_filter != 'ALL') or
        (branch_filter and branch_filter != 'ALL') or
        (date_preset and date_preset != 'ALL') or
        start_date_str or
        end_date_str
    )

    categories_list = ExpenseCategory.objects.annotate(
        expense_count=Count('expenses'),
        expense_total=Sum('expenses__amount')
    ).order_by('sort_order', 'name')
    branches_list = Branch.objects.filter(is_active=True).order_by('name')

    context = {
        'page_obj': page_obj,
        'total_filtered': total_count,
        'kpis': kpis,
        'category_breakdown': category_breakdown,
        'categories': categories_list,
        'branches': branches_list,
        'has_active_filters': has_active_filters,
        'filters': {
            'q': search_query,
            'category_id': category_filter,
            'payment_mode': payment_mode_filter,
            'branch_id': branch_filter,
            'date_preset': date_preset,
            'start_date': start_date_str,
            'end_date': end_date_str,
            'sort': sort_field,
            'direction': sort_direction,
            'page_size': page_size,
        }
    }

    # HTMX Partial swap support
    if request.headers.get('HX-Request'):
        return render(request, 'includes/expenses_table_partial.html', context)

    return render(request, 'expenses.html', context)

def financial_reports_view(request):
    """
    Financial & Administrative Reports Suite matching React ReportsPage.tsx.
    Supports 4 primary tabs:
    1. SESSION_AUDIT: Comprehensive academic session audit with branch & course breakdown
    2. PAYMENT_MODES: Inflow channels reconciliation & share distribution
    3. EXPENSE_CATEGORIES: Center expenditure taxonomy & budget breakdown
    4. STATEMENT_DIRECTORY: Quick links to all 16 financial statements and reports
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_view_reports'):
        messages.error(request, "Access Denied: You do not have permission to view Financial Reports.")
        return redirect('dashboard')

    branches = Branch.objects.filter(is_active=True).order_by('name')
    sessions = AcademicSession.objects.filter(isActive=True).order_by('-start_date')

    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
    selected_branch_id = request.GET.get('branch_id')
    if not selected_branch_id:
        selected_branch_id = scope_b_id

    # Strictly enforce assigned branch isolation for Branch Managers
    if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
        selected_branch_id = str(current_user.branch_id)
        branches = branches.filter(id=current_user.branch_id)

    selected_session_id = request.GET.get('session_id')
    if not selected_session_id:
        selected_session_id = scope_s_id

    active_tab = request.GET.get('tab', 'SESSION_AUDIT').upper()
    if active_tab not in ('SESSION_AUDIT', 'PAYMENT_MODES', 'EXPENSE_CATEGORIES', 'EXTRA_CHARGES', 'STATEMENT_DIRECTORY'):
        active_tab = 'SESSION_AUDIT'

    active_head = normalize_report_head(request.GET.get('head', 'COMBINED'))
    ec_status_filter = request.GET.get('ec_status', 'ALL').strip().upper()
    if ec_status_filter not in ('ALL', 'PENDING', 'PAID'):
        ec_status_filter = 'ALL'
    ec_category_filter = request.GET.get('ec_category', 'ALL').strip() or 'ALL'

    # Target session resolution
    target_session = None
    if selected_session_id != 'ALL':
        target_session = AcademicSession.objects.filter(id=selected_session_id).first()
        if not target_session:
            target_session = AcademicSession.objects.filter(is_current=True).first()
        if not target_session and sessions.exists():
            target_session = sessions.first()
        if target_session:
            selected_session_id = str(target_session.id)

    # 1. SESSION AUDIT DATA
    if active_tab == 'SESSION_AUDIT':
        audit_cache_key = build_cache_key('reports', f"audit_v2_{selected_branch_id}_{selected_session_id}_{active_head}")
        cached_audit = safe_cache_get(audit_cache_key)
        if cached_audit is not None:
            session_audit_data = cached_audit
        else:
            active_admissions = []
            archived_admissions = []
            total_fees_agreed = MONEY_ZERO
            total_collections = MONEY_ZERO
            total_pending_dues = MONEY_ZERO
            tuition_agreed = MONEY_ZERO
            tuition_realized = MONEY_ZERO
            tuition_pending = MONEY_ZERO
            extra_agreed = MONEY_ZERO
            extra_realized = MONEY_ZERO
            extra_pending = MONEY_ZERO
            collection_efficiency = 0.0
            total_expenses = MONEY_ZERO
            net_surplus = MONEY_ZERO
            is_surplus = True
            branch_breakdown = []
            standard_breakdown = []
            monthly_trend = []
            extra_categories_breakdown = []
            trend_totals = {
                'collections': MONEY_ZERO,
                'tuitionCollections': MONEY_ZERO,
                'extraCollections': MONEY_ZERO,
                'expenses': MONEY_ZERO,
                'net': MONEY_ZERO,
                'net_abs': MONEY_ZERO,
                'activeMonthsCount': 0,
                'totalMonthsCount': 0,
            }

            if target_session or selected_session_id == 'ALL':
                adm_qs = StudentAdmission.objects.all().select_related('student', 'branch', 'fee_plan')
                if target_session:
                    adm_qs = adm_qs.filter(session=target_session)
                if selected_branch_id != 'ALL':
                    adm_qs = adm_qs.filter(branch_id=selected_branch_id)

                admissions = list(adm_qs)
                active_admissions = [a for a in admissions if a.is_active]
                archived_admissions = [a for a in admissions if not a.is_active]

                plan_fees_agreed = sum(
                    (a.fee_plan.net_payable if hasattr(a, 'fee_plan') and a.fee_plan and a.fee_plan.net_payable is not None
                     else (a.fee_plan.total_fees if hasattr(a, 'fee_plan') and a.fee_plan else MONEY_ZERO)
                     for a in active_admissions),
                    MONEY_ZERO
                )

                prev_dues_qs = PreviousSessionDue.objects.filter(student__admissions__in=active_admissions).distinct()
                if target_session:
                    prev_dues_qs = prev_dues_qs.filter(current_session=target_session)
                if selected_branch_id != 'ALL':
                    prev_dues_qs = prev_dues_qs.filter(student__admissions__branch_id=selected_branch_id).distinct()
                prev_dues_agg = prev_dues_qs.aggregate(tot_out=Sum('outstanding_amount'), tot_col=Sum('collected_amount'))
                prev_dues_total = prev_dues_agg['tot_out'] or MONEY_ZERO
                prev_dues_collected = prev_dues_agg['tot_col'] or MONEY_ZERO
                prev_dues_pending = max(MONEY_ZERO, prev_dues_total - prev_dues_collected)

                # All-Sessions consolidates across every historical admission, so avoid double-counting carried debt
                tuition_agreed = (plan_fees_agreed + prev_dues_total) if target_session else plan_fees_agreed

                pay_qs = Payment.objects.filter(
                    is_reversed=False,
                ).select_related('branch', 'admission', 'student')
                if target_session:
                    pay_qs = pay_qs.filter(
                        Q(session=target_session) | Q(admission__session=target_session)
                    )
                if selected_branch_id != 'ALL':
                    pay_qs = pay_qs.filter(branch_id=selected_branch_id)
                payments = list(pay_qs)

                tuition_realized = sum((p.tuition_amount for p in payments), MONEY_ZERO)
                extra_receipted_realized = sum(((p.extra_charge_amount or MONEY_ZERO) for p in payments), MONEY_ZERO)

                # Scope paid mapping to active admissions for calculating true pending dues
                active_adm_ids = {a.id for a in active_admissions}
                paid_per_adm = dict(
                    pay_qs.filter(admission_id__in=active_adm_ids).values('admission_id').annotate(
                        tot=Coalesce(Sum(F('total_amount') - F('extra_charge_amount')), Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)))
                    ).values_list('admission_id', 'tot')
                )
                plan_pending_dues = sum(
                    (max(MONEY_ZERO, (a.fee_plan.net_payable if (hasattr(a, 'fee_plan') and a.fee_plan and a.fee_plan.net_payable is not None) else (a.fee_plan.total_fees if hasattr(a, 'fee_plan') and a.fee_plan else MONEY_ZERO)) - paid_per_adm.get(a.id, MONEY_ZERO))
                     for a in active_admissions),
                    MONEY_ZERO
                )
                tuition_pending = (plan_pending_dues + prev_dues_pending) if target_session else plan_pending_dues

                ex_data = _get_scoped_extra_charges_data(
                    branch_id=selected_branch_id,
                    session_id=selected_session_id,
                    target_session=target_session,
                    allowed_branch_ids={b.id for b in branches} if selected_branch_id == 'ALL' else None,
                )
                extra_agreed = ex_data['summary']['totalBilled']
                extra_legacy_realized = ex_data['summary']['legacyPaid']
                extra_realized = extra_receipted_realized + extra_legacy_realized
                extra_pending = ex_data['summary']['totalPending']
                extra_categories_breakdown = ex_data['categoryBreakdown']

                if active_head == 'TUITION':
                    total_fees_agreed = tuition_agreed
                    total_collections = tuition_realized
                    total_pending_dues = tuition_pending
                elif active_head == 'EXTRA':
                    total_fees_agreed = extra_agreed
                    total_collections = extra_realized
                    total_pending_dues = extra_pending
                else:
                    total_fees_agreed = tuition_agreed + extra_agreed
                    total_collections = tuition_realized + extra_realized
                    total_pending_dues = tuition_pending + extra_pending

                collection_efficiency = round((float(total_collections) / float(total_fees_agreed) * 100), 1) if total_fees_agreed and float(total_fees_agreed) > 0 else 0.0

                exp_qs = Expense.objects.all().select_related('category', 'branch')
                sess_end_dt = _session_end_dt(target_session) if target_session else None
                if target_session and target_session.start_date and sess_end_dt:
                    exp_qs = exp_qs.filter(
                        expense_date__gte=target_session.start_date,
                        expense_date__lte=sess_end_dt
                    )
                elif target_session and (not target_session.start_date or not sess_end_dt):
                    exp_qs = exp_qs.none()
                if selected_branch_id != 'ALL':
                    exp_qs = exp_qs.filter(branch_id=selected_branch_id)
                session_expenses = list(exp_qs)
                total_expenses = sum((e.amount for e in session_expenses), MONEY_ZERO)

                net_surplus = total_collections - total_expenses
                is_surplus = net_surplus >= 0

                # Campus & Branch Performance Breakdown
                audit_branches = [b for b in branches if b.id == selected_branch_id] if selected_branch_id != 'ALL' else branches
                for b in audit_branches:
                    b_adms = [a for a in active_admissions if a.branch_id == b.id]
                    b_plan_fees = sum(
                        (a.fee_plan.net_payable if hasattr(a, 'fee_plan') and a.fee_plan and a.fee_plan.net_payable is not None
                         else (a.fee_plan.total_fees if hasattr(a, 'fee_plan') and a.fee_plan else MONEY_ZERO)
                         for a in b_adms),
                        MONEY_ZERO
                    )
                    b_prev_dues = [d for d in prev_dues_qs if d.student_id in {a.student_id for a in b_adms}]
                    b_prev_out = sum((d.outstanding_amount for d in b_prev_dues), MONEY_ZERO)
                    b_prev_col = sum((d.collected_amount for d in b_prev_dues), MONEY_ZERO)
                    b_prev_pend = max(MONEY_ZERO, b_prev_out - b_prev_col)
                    b_tuition_fees = (b_plan_fees + b_prev_out) if target_session else b_plan_fees

                    b_pays = [p for p in payments if p.branch_id == b.id]
                    b_tuition_col = sum((p.tuition_amount for p in b_pays), MONEY_ZERO)
                    b_extra_receipted_col = sum(((p.extra_charge_amount or MONEY_ZERO) for p in b_pays), MONEY_ZERO)
                    b_plan_dues = sum(
                        (max(MONEY_ZERO, (a.fee_plan.net_payable if (hasattr(a, 'fee_plan') and a.fee_plan and a.fee_plan.net_payable is not None) else (a.fee_plan.total_fees if hasattr(a, 'fee_plan') and a.fee_plan else MONEY_ZERO)) - paid_per_adm.get(a.id, MONEY_ZERO))
                         for a in b_adms),
                        MONEY_ZERO
                    )
                    b_tuition_dues = (b_plan_dues + b_prev_pend) if target_session else b_plan_dues

                    b_ex = ex_data['branchMap'].get(b.id, {})
                    b_extra_fees = b_ex.get('billed', MONEY_ZERO)
                    b_extra_col = b_extra_receipted_col + b_ex.get('legacy_paid', MONEY_ZERO)
                    b_extra_dues = b_ex.get('pending', MONEY_ZERO)

                    if active_head == 'TUITION':
                        b_fees, b_col, b_dues = b_tuition_fees, b_tuition_col, b_tuition_dues
                    elif active_head == 'EXTRA':
                        b_fees, b_col, b_dues = b_extra_fees, b_extra_col, b_extra_dues
                    else:
                        b_fees = b_tuition_fees + b_extra_fees
                        b_col = b_tuition_col + b_extra_col
                        b_dues = b_tuition_dues + b_extra_dues

                    b_exp = sum((e.amount for e in session_expenses if e.branch_id == b.id), MONEY_ZERO)
                    b_net = b_col - b_exp
                    b_rate = round((float(b_col) / float(b_fees) * 100), 1) if b_fees and float(b_fees) > 0 else 0.0

                    branch_breakdown.append({
                        'branchId': b.id,
                        'branchName': b.name,
                        'branchCode': b.code,
                        'studentsCount': len(b_adms),
                        'totalFees': b_fees,
                        'collections': b_col,
                        'pendingDues': b_dues,
                        'tuitionFees': b_tuition_fees,
                        'extraFees': b_extra_fees,
                        'tuitionCollections': b_tuition_col,
                        'extraCollections': b_extra_col,
                        'tuitionPending': b_tuition_dues,
                        'extraPending': b_extra_dues,
                        'expenses': b_exp,
                        'netSurplus': b_net,
                        'collectionRate': b_rate,
                    })

                # Standard / Course-wise Performance
                std_map = {}
                for a in active_admissions:
                    std = a.standard or 'General'
                    if std not in std_map:
                        std_map[std] = {'studentCount': 0, 'tuitionFees': MONEY_ZERO, 'tuitionCollected': MONEY_ZERO, 'extraReceiptedCol': MONEY_ZERO}
                    std_map[std]['studentCount'] += 1
                    f_amt = (a.fee_plan.net_payable if hasattr(a, 'fee_plan') and a.fee_plan and a.fee_plan.net_payable is not None
                             else (a.fee_plan.total_fees if hasattr(a, 'fee_plan') and a.fee_plan else MONEY_ZERO))
                    std_map[std]['tuitionFees'] += f_amt

                for p in payments:
                    std = (p.admission.standard or 'General') if p.admission else 'General'
                    if std not in std_map:
                        std_map[std] = {'studentCount': 0, 'tuitionFees': MONEY_ZERO, 'tuitionCollected': MONEY_ZERO, 'extraReceiptedCol': MONEY_ZERO}
                    std_map[std]['tuitionCollected'] += p.tuition_amount
                    std_map[std]['extraReceiptedCol'] += (p.extra_charge_amount or MONEY_ZERO)

                if active_head in ('COMBINED', 'EXTRA'):
                    for std_ex_name in ex_data['standardMap'].keys():
                        if std_ex_name not in std_map:
                            std_map[std_ex_name] = {'studentCount': 0, 'tuitionFees': MONEY_ZERO, 'tuitionCollected': MONEY_ZERO, 'extraReceiptedCol': MONEY_ZERO}

                for std, s_info in std_map.items():
                    s_adms = [a for a in active_admissions if (a.standard or 'General') == std]
                    s_tuition_dues = sum(
                        (max(MONEY_ZERO, (a.fee_plan.net_payable if (hasattr(a, 'fee_plan') and a.fee_plan and a.fee_plan.net_payable is not None) else (a.fee_plan.total_fees if hasattr(a, 'fee_plan') and a.fee_plan else MONEY_ZERO)) - paid_per_adm.get(a.id, MONEY_ZERO))
                         for a in s_adms),
                        MONEY_ZERO
                    )
                    s_ex = ex_data['standardMap'].get(std, {})
                    s_extra_fees = s_ex.get('billed', MONEY_ZERO)
                    s_extra_col = s_info['extraReceiptedCol'] + s_ex.get('legacy_paid', MONEY_ZERO)
                    s_extra_dues = s_ex.get('pending', MONEY_ZERO)

                    if active_head == 'TUITION':
                        s_fees, s_col, s_dues = s_info['tuitionFees'], s_info['tuitionCollected'], s_tuition_dues
                    elif active_head == 'EXTRA':
                        s_fees, s_col, s_dues = s_extra_fees, s_extra_col, s_extra_dues
                        if s_fees == MONEY_ZERO and s_col == MONEY_ZERO and s_dues == MONEY_ZERO:
                            continue
                    else:
                        s_fees = s_info['tuitionFees'] + s_extra_fees
                        s_col = s_info['tuitionCollected'] + s_extra_col
                        s_dues = s_tuition_dues + s_extra_dues

                    s_rate = round((float(s_col) / float(s_fees) * 100), 1) if s_fees and float(s_fees) > 0 else 0.0
                    standard_breakdown.append({
                        'standard': std,
                        'studentCount': s_info['studentCount'],
                        'totalFees': s_fees,
                        'collected': s_col,
                        'pendingDues': s_dues,
                        'tuitionFees': s_info['tuitionFees'],
                        'extraFees': s_extra_fees,
                        'tuitionCollected': s_info['tuitionCollected'],
                        'extraCollected': s_extra_col,
                        'collectionRate': s_rate,
                    })
                standard_breakdown.sort(key=lambda s: (s['studentCount'], float(s['totalFees'])), reverse=True)

                # Monthly Inflow vs Outflow Trend
                month_names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
                m_trend_map = {}

                def _ensure_month_slot(y_val, m_val):
                    mk = f"{y_val}-{m_val:02d}"
                    if mk not in m_trend_map:
                        m_trend_map[mk] = {
                            'monthKey': mk,
                            'monthLabel': f"{month_names[m_val-1]} {y_val}",
                            'tuitionCollections': MONEY_ZERO,
                            'extraCollections': MONEY_ZERO,
                            'collections': MONEY_ZERO,
                            'expenses': MONEY_ZERO,
                        }
                    return mk

                if target_session and target_session.start_date and target_session.end_date:
                    start_local = timezone.localtime(target_session.start_date) if timezone.is_aware(target_session.start_date) else target_session.start_date
                    end_local = timezone.localtime(target_session.end_date) if timezone.is_aware(target_session.end_date) else target_session.end_date
                    cur_dt = start_local.replace(day=1)
                    end_dt = end_local.replace(day=1)
                    iters = 0
                    while cur_dt <= end_dt and iters < 36:
                        iters += 1
                        _ensure_month_slot(cur_dt.year, cur_dt.month)
                        if cur_dt.month == 12:
                            cur_dt = cur_dt.replace(year=cur_dt.year + 1, month=1, day=1)
                        else:
                            cur_dt = cur_dt.replace(month=cur_dt.month + 1, day=1)
                else:
                    trans_years = set()
                    for p in payments:
                        p_dt = timezone.localtime(p.payment_date) if timezone.is_aware(p.payment_date) else p.payment_date
                        trans_years.add(p_dt.year)
                    for e in session_expenses:
                        e_dt = timezone.localtime(e.expense_date) if timezone.is_aware(e.expense_date) else e.expense_date
                        trans_years.add(e_dt.year)
                    if not trans_years:
                        trans_years.add(timezone.localtime().year)
                    for y in sorted(trans_years):
                        for m in range(1, 13):
                            _ensure_month_slot(y, m)

                for p in payments:
                    p_dt = timezone.localtime(p.payment_date) if timezone.is_aware(p.payment_date) else p.payment_date
                    k = _ensure_month_slot(p_dt.year, p_dt.month)
                    m_trend_map[k]['tuitionCollections'] += p.tuition_amount
                    m_trend_map[k]['extraCollections'] += (p.extra_charge_amount or MONEY_ZERO)

                for mk, leg_amt in ex_data['monthlyLegacyMap'].items():
                    if leg_amt > MONEY_ZERO and mk in m_trend_map:
                        m_trend_map[mk]['extraCollections'] += leg_amt
                    elif leg_amt > MONEY_ZERO:
                        y_str, m_str = mk.split('-')
                        _ensure_month_slot(int(y_str), int(m_str))
                        m_trend_map[mk]['extraCollections'] += leg_amt

                for e in session_expenses:
                    e_dt = timezone.localtime(e.expense_date) if timezone.is_aware(e.expense_date) else e.expense_date
                    k = _ensure_month_slot(e_dt.year, e_dt.month)
                    m_trend_map[k]['expenses'] += e.amount

                monthly_trend = sorted(m_trend_map.values(), key=lambda x: x['monthKey'])
                trend_tot_col = MONEY_ZERO
                trend_tot_tui = MONEY_ZERO
                trend_tot_ext = MONEY_ZERO
                trend_tot_exp = MONEY_ZERO
                active_months_count = 0

                for item in monthly_trend:
                    if active_head == 'TUITION':
                        item['collections'] = item['tuitionCollections']
                    elif active_head == 'EXTRA':
                        item['collections'] = item['extraCollections']
                    else:
                        item['collections'] = item['tuitionCollections'] + item['extraCollections']
                    item['net'] = item['collections'] - item['expenses']
                    item['net_abs'] = abs(item['net'])
                    has_act = (item['collections'] > 0 or item['expenses'] > 0)
                    item['has_activity'] = has_act
                    if has_act:
                        active_months_count += 1
                    trend_tot_col += item['collections']
                    trend_tot_tui += item['tuitionCollections']
                    trend_tot_ext += item['extraCollections']
                    trend_tot_exp += item['expenses']

                trend_tot_net = trend_tot_col - trend_tot_exp
                trend_totals = {
                    'collections': trend_tot_col,
                    'tuitionCollections': trend_tot_tui,
                    'extraCollections': trend_tot_ext,
                    'expenses': trend_tot_exp,
                    'net': trend_tot_net,
                    'net_abs': abs(trend_tot_net),
                    'activeMonthsCount': active_months_count,
                    'totalMonthsCount': len(monthly_trend),
                }

            session_audit_data = {
                'session': {
                    'id': target_session.id if target_session else None,
                    'name': target_session.name if target_session else 'Consolidated',
                    'displayName': target_session.display_name if target_session else 'All Academic Sessions (Consolidated)',
                    'isCurrent': target_session.is_current if target_session else False,
                    'startDate': target_session.start_date.isoformat() if (target_session and target_session.start_date) else '',
                    'endDate': target_session.end_date.isoformat() if (target_session and target_session.end_date) else '',
                },
                'summary': {
                    'reportHead': active_head,
                    'activeAdmissions': len(active_admissions),
                    'archivedAdmissions': len(archived_admissions),
                    'totalFeesAgreed': total_fees_agreed,
                    'totalCollections': total_collections,
                    'totalPendingDues': total_pending_dues,
                    'tuitionAgreed': tuition_agreed,
                    'tuitionRealized': tuition_realized,
                    'tuitionPending': tuition_pending,
                    'extraAgreed': extra_agreed,
                    'extraRealized': extra_realized,
                    'extraPending': extra_pending,
                    'collectionEfficiency': collection_efficiency,
                    'totalExpenses': total_expenses,
                    'netSurplus': net_surplus,
                    'isSurplus': is_surplus,
                },
                'branchBreakdown': branch_breakdown,
                'standardBreakdown': standard_breakdown,
                'monthlyTrend': monthly_trend,
                'monthlyTrendTotals': trend_totals,
                'extraChargesCategories': extra_categories_breakdown,
            }
            safe_cache_set(audit_cache_key, session_audit_data, TTL_REPORTS)
    else:
        session_audit_data = {
            'session': {
                'id': target_session.id if target_session else None,
                'name': target_session.name if target_session else 'Consolidated',
                'displayName': target_session.display_name if target_session else 'Academic Session',
                'isCurrent': target_session.is_current if target_session else False,
                'startDate': target_session.start_date.isoformat() if (target_session and target_session.start_date) else '',
                'endDate': target_session.end_date.isoformat() if (target_session and target_session.end_date) else '',
            },
            'summary': {
                'reportHead': active_head,
                'activeAdmissions': 0, 'archivedAdmissions': 0, 'totalFeesAgreed': MONEY_ZERO,
                'totalCollections': MONEY_ZERO, 'totalPendingDues': MONEY_ZERO,
                'tuitionAgreed': MONEY_ZERO, 'tuitionRealized': MONEY_ZERO, 'tuitionPending': MONEY_ZERO,
                'extraAgreed': MONEY_ZERO, 'extraRealized': MONEY_ZERO, 'extraPending': MONEY_ZERO,
                'collectionEfficiency': 0.0,
                'totalExpenses': MONEY_ZERO, 'netSurplus': MONEY_ZERO, 'isSurplus': True,
            },
            'branchBreakdown': [], 'standardBreakdown': [], 'monthlyTrend': [],
            'extraChargesCategories': [],
            'monthlyTrendTotals': {
                'collections': MONEY_ZERO, 'tuitionCollections': MONEY_ZERO, 'extraCollections': MONEY_ZERO,
                'expenses': MONEY_ZERO, 'net': MONEY_ZERO, 'net_abs': MONEY_ZERO,
                'activeMonthsCount': 0, 'totalMonthsCount': 0,
            },
        }

    # 2. PAYMENT MODES DATA
    if active_tab == 'PAYMENT_MODES':
        pay_modes_cache_key = build_cache_key('reports', f"pay_modes_v2_{selected_branch_id}_{selected_session_id}_{active_head}")
        cached_modes = safe_cache_get(pay_modes_cache_key)
        if cached_modes is not None:
            payment_modes_data = cached_modes
        else:
            p_modes_qs = Payment.objects.filter(is_reversed=False)
            if selected_branch_id != 'ALL':
                p_modes_qs = p_modes_qs.filter(branch_id=selected_branch_id)
            if selected_session_id != 'ALL':
                p_modes_qs = p_modes_qs.filter(
                    Q(session_id=selected_session_id) | Q(admission__session_id=selected_session_id)
                )

            mode_map = {
                'CASH': {'amount': MONEY_ZERO, 'tuitionAmount': MONEY_ZERO, 'extraAmount': MONEY_ZERO, 'count': 0},
                'UPI': {'amount': MONEY_ZERO, 'tuitionAmount': MONEY_ZERO, 'extraAmount': MONEY_ZERO, 'count': 0},
                'BANK_TRANSFER': {'amount': MONEY_ZERO, 'tuitionAmount': MONEY_ZERO, 'extraAmount': MONEY_ZERO, 'count': 0},
                'CHEQUE': {'amount': MONEY_ZERO, 'tuitionAmount': MONEY_ZERO, 'extraAmount': MONEY_ZERO, 'count': 0},
                'OTHER': {'amount': MONEY_ZERO, 'tuitionAmount': MONEY_ZERO, 'extraAmount': MONEY_ZERO, 'count': 0},
            }
            tot_col_modes = MONEY_ZERO
            tot_tui_modes = MONEY_ZERO
            tot_ext_modes = MONEY_ZERO
            tot_txns_modes = 0

            for row in p_modes_qs.values('payment_mode', 'total_amount', 'extra_charge_amount'):
                m_key = (row['payment_mode'] or 'OTHER').upper()
                tot_amt = row['total_amount'] or MONEY_ZERO
                ext_amt = row['extra_charge_amount'] or MONEY_ZERO
                tui_amt = max(MONEY_ZERO, tot_amt - ext_amt)

                if active_head == 'TUITION':
                    if tui_amt <= MONEY_ZERO:
                        continue
                    eff_amt = tui_amt
                elif active_head == 'EXTRA':
                    if ext_amt <= MONEY_ZERO:
                        continue
                    eff_amt = ext_amt
                else:
                    eff_amt = tot_amt

                if m_key not in mode_map:
                    mode_map[m_key] = {'amount': MONEY_ZERO, 'tuitionAmount': MONEY_ZERO, 'extraAmount': MONEY_ZERO, 'count': 0}
                mode_map[m_key]['amount'] += eff_amt
                mode_map[m_key]['tuitionAmount'] += tui_amt
                mode_map[m_key]['extraAmount'] += ext_amt
                mode_map[m_key]['count'] += 1
                tot_col_modes += eff_amt
                tot_tui_modes += tui_amt
                tot_ext_modes += ext_amt
                tot_txns_modes += 1

            modes_list = []
            for m_key, m_info in mode_map.items():
                pct = round((float(m_info['amount']) / float(tot_col_modes) * 100), 1) if tot_col_modes and float(tot_col_modes) > 0 else 0.0
                avg = round(float(m_info['amount']) / m_info['count'], 2) if m_info['count'] > 0 else 0.0
                modes_list.append({
                    'mode': m_key,
                    'label': m_key.replace('_', ' '),
                    'amount': m_info['amount'],
                    'tuitionAmount': m_info['tuitionAmount'],
                    'extraAmount': m_info['extraAmount'],
                    'count': m_info['count'],
                    'average': avg,
                    'percentage': pct,
                })
            modes_list.sort(key=lambda x: x['amount'], reverse=True)
            payment_modes_data = {
                'reportHead': active_head,
                'totalCollected': tot_col_modes,
                'tuitionCollected': tot_tui_modes,
                'extraCollected': tot_ext_modes,
                'totalTransactions': tot_txns_modes,
                'modes': modes_list,
            }
            safe_cache_set(pay_modes_cache_key, payment_modes_data, TTL_REPORTS)
    else:
        payment_modes_data = {
            'reportHead': active_head,
            'totalCollected': MONEY_ZERO,
            'tuitionCollected': MONEY_ZERO,
            'extraCollected': MONEY_ZERO,
            'totalTransactions': 0,
            'modes': [],
        }

    # 3. EXPENSE CATEGORIES DATA
    if active_tab == 'EXPENSE_CATEGORIES':
        exp_cats_cache_key = build_cache_key('reports', f"exp_cats_{selected_branch_id}_{selected_session_id}")
        cached_cats = safe_cache_get(exp_cats_cache_key)
        if cached_cats is not None:
            expense_categories_data = cached_cats
        else:
            e_cats_qs = Expense.objects.all()
            if selected_branch_id != 'ALL':
                e_cats_qs = e_cats_qs.filter(branch_id=selected_branch_id)
            e_cat_end_dt = _session_end_dt(target_session) if (selected_session_id != 'ALL' and target_session) else None
            if selected_session_id != 'ALL' and target_session and target_session.start_date and e_cat_end_dt:
                e_cats_qs = e_cats_qs.filter(expense_date__gte=target_session.start_date, expense_date__lte=e_cat_end_dt)
            elif selected_session_id != 'ALL' and target_session and (not target_session.start_date or not e_cat_end_dt):
                e_cats_qs = e_cats_qs.none()

            cat_aggs = e_cats_qs.values('category_id', 'category__name').annotate(
                total_amt=Sum('amount'),
                voucher_count=Count('id')
            )
            cat_map = {}
            tot_exp_cats = MONEY_ZERO
            tot_vouchers_cats = 0
            for row in cat_aggs:
                c_id = row['category_id'] or 'uncategorized'
                c_name = row['category__name'] or 'General Operations'
                amt = row['total_amt'] or MONEY_ZERO
                cnt = row['voucher_count'] or 0
                if c_id not in cat_map:
                    cat_map[c_id] = {'categoryId': c_id, 'categoryName': c_name, 'amount': MONEY_ZERO, 'count': 0}
                cat_map[c_id]['amount'] += amt
                cat_map[c_id]['count'] += cnt
                tot_exp_cats += amt
                tot_vouchers_cats += cnt

            categories_list = []
            for c_id, c_info in cat_map.items():
                pct = round((float(c_info['amount']) / float(tot_exp_cats) * 100), 1) if tot_exp_cats and float(tot_exp_cats) > 0 else 0.0
                avg = round(float(c_info['amount']) / c_info['count'], 2) if c_info['count'] > 0 else 0.0
                categories_list.append({
                    'categoryId': c_id,
                    'categoryName': c_info['categoryName'],
                    'amount': c_info['amount'],
                    'count': c_info['count'],
                    'average': avg,
                    'percentage': pct,
                })
            categories_list.sort(key=lambda x: x['amount'], reverse=True)
            expense_categories_data = {
                'totalExpenses': tot_exp_cats,
                'totalVouchers': tot_vouchers_cats,
                'categories': categories_list,
            }
            safe_cache_set(exp_cats_cache_key, expense_categories_data, TTL_REPORTS)
    else:
        expense_categories_data = {
            'totalExpenses': MONEY_ZERO,
            'totalVouchers': 0,
            'categories': [],
        }

    # 4. EXTRA CHARGES & ADD-ONS DEDICATED REPORT DATA
    if active_tab == 'EXTRA_CHARGES':
        extra_charges_report = _get_scoped_extra_charges_data(
            branch_id=selected_branch_id,
            session_id=selected_session_id,
            target_session=target_session,
            status_filter=ec_status_filter,
            category_id=ec_category_filter,
            allowed_branch_ids={b.id for b in branches} if selected_branch_id == 'ALL' else None,
        )
    else:
        extra_charges_report = {
            'summary': {
                'totalBilled': MONEY_ZERO, 'totalPaid': MONEY_ZERO, 'totalPending': MONEY_ZERO,
                'receiptedPaid': MONEY_ZERO, 'legacyPaid': MONEY_ZERO, 'recoveryRate': 0.0,
                'totalItems': 0, 'totalStudents': 0, 'pendingStudents': 0, 'categoryCount': 0,
                'filteredCount': 0, 'filteredBilled': MONEY_ZERO, 'filteredPaid': MONEY_ZERO, 'filteredPending': MONEY_ZERO,
            },
            'categoryBreakdown': [],
            'items': [],
        }

    # EXPORT HANDLING
    export_type = request.GET.get('export')
    branch_name_label = 'All Branches'
    if selected_branch_id != 'ALL':
        b_match = Branch.objects.filter(id=selected_branch_id).first()
        if b_match:
            branch_name_label = b_match.name

    session_name_label = target_session.name if target_session else 'All Sessions'

    if export_type in ('excel', 'pdf'):
        if not has_permission(current_user, 'can_export_reports'):
            messages.error(request, "Access Denied: You do not have permission to export financial reports.")
            return HttpResponse("Access Denied: You do not have permission to export financial reports.", status=403)

    if export_type == 'excel':
        if active_tab == 'SESSION_AUDIT':
            content = export_session_audit_excel(session_audit_data, {
                'branch_name': branch_name_label,
                'session_name': session_name_label,
                'report_head': active_head,
            })
            resp = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            resp['Content-Disposition'] = f'attachment; filename="Session_Audit_{session_name_label}_{active_head}.xlsx"'
            return resp
        elif active_tab == 'PAYMENT_MODES':
            content = export_payment_modes_excel(payment_modes_data, {
                'branch_name': branch_name_label,
                'session_name': session_name_label,
                'report_head': active_head,
            })
            resp = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            resp['Content-Disposition'] = f'attachment; filename="Payment_Modes_Summary_{active_head}.xlsx"'
            return resp
        elif active_tab == 'EXPENSE_CATEGORIES':
            content = export_expense_categories_excel(expense_categories_data, {
                'branch_name': branch_name_label,
            })
            resp = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            resp['Content-Disposition'] = 'attachment; filename="Expense_Categories_Summary.xlsx"'
            return resp
        elif active_tab == 'EXTRA_CHARGES':
            content = export_extra_charges_report_excel(extra_charges_report, {
                'branch_name': branch_name_label,
                'session_name': session_name_label,
            })
            resp = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            resp['Content-Disposition'] = f'attachment; filename="Extra_Charges_Report_{session_name_label}.xlsx"'
            return resp

    if export_type == 'pdf':
        if active_tab == 'SESSION_AUDIT':
            content = export_session_audit_pdf(session_audit_data, {
                'branch_name': branch_name_label,
                'session_name': session_name_label,
                'report_head': active_head,
            })
            resp = HttpResponse(content, content_type='application/pdf')
            resp['Content-Disposition'] = f'attachment; filename="Session_Audit_{session_name_label.replace(" ", "_")}_{active_head}.pdf"'
            return resp
        elif active_tab == 'PAYMENT_MODES':
            content = export_payment_modes_pdf(payment_modes_data, {
                'branch_name': branch_name_label,
                'session_name': session_name_label,
                'report_head': active_head,
            })
            resp = HttpResponse(content, content_type='application/pdf')
            resp['Content-Disposition'] = f'attachment; filename="Payment_Modes_Summary_{active_head}.pdf"'
            return resp
        elif active_tab == 'EXPENSE_CATEGORIES':
            content = export_expense_categories_pdf(expense_categories_data, {
                'branch_name': branch_name_label,
            })
            resp = HttpResponse(content, content_type='application/pdf')
            resp['Content-Disposition'] = 'attachment; filename="Expense_Categories_Summary.pdf"'
            return resp
        elif active_tab == 'EXTRA_CHARGES':
            content = export_extra_charges_report_pdf(extra_charges_report, {
                'branch_name': branch_name_label,
                'session_name': session_name_label,
            })
            resp = HttpResponse(content, content_type='application/pdf')
            resp['Content-Disposition'] = f'attachment; filename="Extra_Charges_Report_{session_name_label.replace(" ", "_")}.pdf"'
            return resp

    # JSON API Handshake
    if request.GET.get('format') == 'json':
        if active_tab == 'PAYMENT_MODES':
            return JsonResponse({'success': True, **payment_modes_data})
        elif active_tab == 'EXPENSE_CATEGORIES':
            return JsonResponse({'success': True, **expense_categories_data})
        elif active_tab == 'EXTRA_CHARGES':
            return JsonResponse({
                'success': True,
                'summary': extra_charges_report['summary'],
                'categoryBreakdown': extra_charges_report['categoryBreakdown'],
                'itemsCount': len(extra_charges_report['items']),
            })
        else:
            return JsonResponse({'success': True, **session_audit_data})

    extra_charge_categories_list = list(ExtraChargeCategory.objects.filter(is_active=True).order_by('sort_order', 'name'))

    context = {
        'active_tab': active_tab,
        'active_head': active_head,
        'ec_status_filter': ec_status_filter,
        'ec_category_filter': ec_category_filter,
        'extra_charge_categories': extra_charge_categories_list,
        'branches': branches,
        'sessions': sessions,
        'selected_branch_id': selected_branch_id,
        'selected_session_id': selected_session_id,
        'target_session': target_session,
        'session_audit': session_audit_data,
        'payment_modes': payment_modes_data,
        'expense_categories': expense_categories_data,
        'extra_charges_report': extra_charges_report,
        'printed_date': timezone.localtime().strftime('%d %B %Y'),
    }

    return render(request, 'reports.html', context)


def daily_reports_view(request):
    """
    Day Book & Unified Daily Financial Statement matching React DailyReportsPage.tsx.
    Supports DAILY, MONTHLY, and CUSTOM modes, dual collections & expenses ledgers,
    mode-based cash reconciliation, HTMX search, official print modal, and Excel/PDF exports.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_view_daily_reports'):
        if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
            return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to view Daily Reports / Day Book.'}, status=403)
        messages.error(request, "Access Denied: You do not have permission to view Daily Reports / Day Book.")
        return redirect('dashboard')

    branches = Branch.objects.filter(is_active=True).order_by('name')
    sessions = AcademicSession.objects.filter(isActive=True).order_by('-start_date')

    scope_b_id, scope_s_id, scope_b, scope_s = get_active_scope(request)
    selected_branch_id = request.GET.get('branch_id') or scope_b_id

    # Strictly enforce assigned branch isolation for Branch Managers
    if current_user and current_user.is_branch_manager and current_user.branch_id and has_permission(current_user, 'restricted_to_assigned_branch'):
        selected_branch_id = str(current_user.branch_id)
        branches = branches.filter(id=current_user.branch_id)

    selected_session_id = request.GET.get('session_id') or scope_s_id

    modes_list = [m.upper() for m in request.GET.getlist('mode') if m]
    active_mode = 'DAILY'
    for m in modes_list:
        if m in ('MONTHLY', 'CUSTOM'):
            active_mode = m
            break
    else:
        if modes_list:
            active_mode = modes_list[0]
    if active_mode not in ('DAILY', 'MONTHLY', 'CUSTOM'):
        active_mode = 'DAILY'

    local_now = timezone.localtime()
    today_str = local_now.strftime('%Y-%m-%d')
    daily_date = request.GET.get('date') or today_str

    try:
        selected_month = int(request.GET.get('month', local_now.month - 1))
        if selected_month < 0 or selected_month > 11:
            selected_month = local_now.month - 1
    except (ValueError, TypeError):
        selected_month = local_now.month - 1

    try:
        selected_year = int(request.GET.get('year', local_now.year))
        if selected_year < 1900 or selected_year > 2100:
            selected_year = local_now.year
    except (ValueError, TypeError):
        selected_year = local_now.year

    month_start_date = local_now.date().replace(day=1)
    custom_start_date = request.GET.get('start_date') or month_start_date.strftime('%Y-%m-%d')
    custom_end_date = request.GET.get('end_date') or today_str

    # Date range calculations
    if active_mode == 'DAILY':
        try:
            d_obj = datetime.strptime(daily_date, '%Y-%m-%d').date()
        except ValueError:
            d_obj = local_now.date()
            daily_date = today_str
        start_dt = timezone.make_aware(datetime.combine(d_obj, datetime.min.time()))
        end_dt = timezone.make_aware(datetime.combine(d_obj, datetime.max.time()))
        period_label = f"Daily Statement: {d_obj.strftime('%d %B %Y')}"

    elif active_mode == 'MONTHLY':
        m_1based = (selected_month % 12) + 1
        num_days = calendar.monthrange(selected_year, m_1based)[1]
        start_dt = timezone.make_aware(datetime(selected_year, m_1based, 1, 0, 0, 0))
        end_dt = timezone.make_aware(datetime.combine(datetime(selected_year, m_1based, num_days).date(), datetime.max.time()))
        period_label = f"Monthly Statement: {calendar.month_name[m_1based]} {selected_year}"

    else:  # CUSTOM
        try:
            s_obj = datetime.strptime(custom_start_date, '%Y-%m-%d').date()
        except ValueError:
            s_obj = month_start_date
            custom_start_date = s_obj.strftime('%Y-%m-%d')
        try:
            e_obj = datetime.strptime(custom_end_date, '%Y-%m-%d').date()
        except ValueError:
            e_obj = local_now.date()
            custom_end_date = today_str
        if s_obj > e_obj:
            s_obj, e_obj = e_obj, s_obj
            custom_start_date, custom_end_date = s_obj.strftime('%Y-%m-%d'), e_obj.strftime('%Y-%m-%d')
        start_dt = timezone.make_aware(datetime.combine(s_obj, datetime.min.time()))
        end_dt = timezone.make_aware(datetime.combine(e_obj, datetime.max.time()))
        period_label = f"Custom Range: {s_obj.strftime('%d %b %Y')} to {e_obj.strftime('%d %b %Y')}"

    active_head = normalize_report_head(request.GET.get('head', 'COMBINED'))

    # Query Payments & Expenses
    pay_qs = Payment.objects.filter(
        payment_date__gte=start_dt,
        payment_date__lte=end_dt
    ).select_related('student', 'branch', 'session', 'admission', 'received_by').prefetch_related(
        'extra_charge_allocations__extra_charge__category'
    ).order_by('-payment_date')

    # Query Fee Refunds/Reversals executed during this reporting period
    refund_qs = Payment.objects.filter(
        is_reversed=True,
        reversed_at__gte=start_dt,
        reversed_at__lte=end_dt
    ).select_related('student', 'branch', 'session', 'admission', 'reversed_by').prefetch_related(
        'extra_charge_allocations__extra_charge__category'
    ).order_by('-reversed_at')

    if selected_branch_id != 'ALL':
        pay_qs = pay_qs.filter(branch_id=selected_branch_id)
        refund_qs = refund_qs.filter(branch_id=selected_branch_id)
    if selected_session_id != 'ALL':
        pay_qs = pay_qs.filter(Q(session_id=selected_session_id) | Q(admission__session_id=selected_session_id))
        refund_qs = refund_qs.filter(Q(session_id=selected_session_id) | Q(admission__session_id=selected_session_id))

    exp_qs = Expense.objects.filter(
        expense_date__gte=start_dt,
        expense_date__lte=end_dt
    ).select_related('category', 'branch', 'created_by').order_by('-expense_date')

    if selected_branch_id != 'ALL':
        exp_qs = exp_qs.filter(branch_id=selected_branch_id)

    raw_payments = list(pay_qs)
    payments = []
    for p in raw_payments:
        split = _split_payment_by_head(p, active_head)
        if not split['matches_head']:
            continue
        p.report_head_type = split['head_type']
        p.report_head_label = split['head_label']
        p.report_effective_amount = split['effective_amount']
        p.report_tuition_amount = split['tuition_amount']
        p.report_extra_amount = split['extra_amount']
        p.report_extra_items = split['extra_items_summary']
        payments.append(p)

    raw_refunds = list(refund_qs)
    refunds = []
    for r in raw_refunds:
        r_split = _split_payment_by_head(r, active_head)
        if not r_split['matches_head']:
            continue
        r.report_head_type = r_split['head_type']
        r.report_head_label = r_split['head_label']
        r.report_effective_amount = r_split['effective_amount']
        r.report_tuition_amount = r_split['tuition_amount']
        r.report_extra_amount = r_split['extra_amount']
        r.report_extra_items = r_split['extra_items_summary']
        refunds.append(r)

    expenses = list(exp_qs)

    total_collections = sum((p.report_effective_amount for p in payments), MONEY_ZERO)
    tuition_collections = sum((p.report_tuition_amount for p in payments), MONEY_ZERO) if active_head != 'EXTRA' else MONEY_ZERO
    extra_collections = sum((p.report_extra_amount for p in payments), MONEY_ZERO) if active_head != 'TUITION' else MONEY_ZERO
    collections_count = len(payments)
    total_refunds = sum((r.report_effective_amount for r in refunds), MONEY_ZERO)
    refunds_count = len(refunds)
    total_expenses = sum((e.amount for e in expenses), MONEY_ZERO)
    expenses_count = len(expenses)
    net_movement = total_collections - total_expenses - total_refunds
    is_profit = net_movement >= 0

    # Mode and Category breakdowns (normalized uppercase)
    collections_by_mode = {}
    for p in payments:
        m = str(p.payment_mode or 'OTHER').strip().upper()
        if m not in collections_by_mode:
            collections_by_mode[m] = {'amount': MONEY_ZERO, 'count': 0}
        collections_by_mode[m]['amount'] += p.report_effective_amount
        collections_by_mode[m]['count'] += 1

    expenses_by_mode = {}
    for e in expenses:
        m = str(e.payment_mode or 'OTHER').strip().upper()
        if m not in expenses_by_mode:
            expenses_by_mode[m] = {'amount': MONEY_ZERO, 'count': 0}
        expenses_by_mode[m]['amount'] += e.amount
        expenses_by_mode[m]['count'] += 1

    expenses_by_category = {}
    for e in expenses:
        cat = e.category.name if e.category else 'General Expense'
        if cat not in expenses_by_category:
            expenses_by_category[cat] = {'amount': MONEY_ZERO, 'count': 0}
        expenses_by_category[cat]['amount'] += e.amount
        expenses_by_category[cat]['count'] += 1

    # Search Filtering
    q_col = request.GET.get('q_col', '').strip().lower()
    q_exp = request.GET.get('q_exp', '').strip().lower()

    filtered_collections = payments
    if q_col:
        tokens = q_col.split()
        filtered_collections = [
            p for p in filtered_collections
            if all(
                t in f"{p.student.full_name if p.student else ''} {p.receipt_number} {p.admission.roll_number if p.admission else ''} {p.admission.standard if p.admission else ''} {p.payment_mode} {p.reference_number or ''} {p.report_head_label} {p.report_extra_items}".lower()
                for t in tokens
            )
        ]

    filtered_expenses = expenses
    if q_exp:
        tokens = q_exp.split()
        filtered_expenses = [
            e for e in filtered_expenses
            if all(
                t in f"{e.description or ''} {e.vendor or ''} {e.category.name if e.category else ''} {e.reference_number or ''} {e.payment_mode}".lower()
                for t in tokens
            )
        ]

    filtered_collections_sum = sum((p.report_effective_amount for p in filtered_collections), MONEY_ZERO) if q_col else total_collections
    filtered_tuition_sum = sum((p.report_tuition_amount for p in filtered_collections), MONEY_ZERO) if (q_col and active_head != 'EXTRA') else tuition_collections
    filtered_extra_sum = sum((p.report_extra_amount for p in filtered_collections), MONEY_ZERO) if (q_col and active_head != 'TUITION') else extra_collections
    filtered_collections_count = len(filtered_collections) if q_col else collections_count
    filtered_expenses_sum = sum((e.amount for e in filtered_expenses), MONEY_ZERO) if q_exp else total_expenses
    filtered_expenses_count = len(filtered_expenses) if q_exp else expenses_count
    filtered_net = filtered_collections_sum - filtered_expenses_sum - total_refunds

    # Statement Payload for Exports & APIs
    statement_data = {
        'period': {
            'startDate': start_dt.isoformat(),
            'endDate': end_dt.isoformat(),
        },
        'summary': {
            'reportHead': active_head,
            'totalCollections': filtered_collections_sum,
            'tuitionCollections': filtered_tuition_sum,
            'extraCollections': filtered_extra_sum,
            'collectionsCount': filtered_collections_count,
            'totalExpenses': filtered_expenses_sum,
            'expensesCount': filtered_expenses_count,
            'totalRefunds': total_refunds,
            'refundsCount': refunds_count,
            'netMovement': filtered_net,
            'isProfit': filtered_net >= 0,
            'grossTotalCollections': total_collections,
            'grossTotalExpenses': total_expenses,
            'collectionsByMode': collections_by_mode,
            'expensesByMode': expenses_by_mode,
            'expensesByCategory': expenses_by_category,
        },
        'collections': [
            {
                'id': p.id,
                'receiptNumber': p.receipt_number,
                'paymentDate': p.payment_date.isoformat(),
                'totalAmount': p.report_effective_amount,
                'fullReceiptAmount': p.total_amount,
                'tuitionAmount': p.report_tuition_amount,
                'extraAmount': p.report_extra_amount,
                'headType': p.report_head_type,
                'headLabel': p.report_head_label,
                'extraItems': p.report_extra_items,
                'paymentMode': p.payment_mode,
                'referenceNumber': p.reference_number or '—',
                'receivedBy': p.received_by_display,
                'receivedByRole': p.received_by_role_display,
                'studentName': p.student.full_name if p.student else '—',
                'studentCode': p.student.student_code if p.student else '—',
                'parentPhone': p.student.parent_phone if p.student else '—',
                'rollNumber': p.admission.roll_number if p.admission else '—',
                'standard': p.admission.standard if p.admission else '—',
                'branchName': p.branch.name if p.branch else '—',
                'sessionName': p.session.display_name if p.session else '—',
                'isReversed': p.is_reversed,
                'reversalReason': p.reversal_reason or '',
            }
            for p in filtered_collections
        ],
        'refunds': [
            {
                'id': r.id,
                'receiptNumber': r.receipt_number,
                'reversedAt': r.reversed_at.isoformat() if r.reversed_at else '',
                'totalAmount': r.report_effective_amount,
                'headType': r.report_head_type,
                'headLabel': r.report_head_label,
                'paymentMode': r.payment_mode,
                'reversalReason': r.reversal_reason or '—',
                'reversedBy': r.reversed_by.name if r.reversed_by else (r.received_by.name if r.received_by else 'Admin'),
                'studentName': r.student.full_name if r.student else '—',
                'studentCode': r.student.student_code if r.student else '—',
                'rollNumber': r.admission.roll_number if r.admission else '—',
                'standard': r.admission.standard if r.admission else '—',
                'branchName': r.branch.name if r.branch else '—',
            }
            for r in refunds
        ],
        'expenses': [
            {
                'id': e.id,
                'referenceNumber': e.reference_number or '—',
                'recordedBy': e.created_by_display,
                'recordedByRole': e.created_by_role_display,
                'expenseDate': e.expense_date.isoformat(),
                'amount': e.amount,
                'paymentMode': e.payment_mode,
                'description': e.description or '—',
                'vendor': e.vendor or '—',
                'paidTo': e.vendor or '—',
                'categoryName': e.category.name if e.category else 'General Expense',
                'branchName': e.branch.name if e.branch else '—',
            }
            for e in filtered_expenses
        ],
    }

    # EXPORT HANDLING
    export_type = request.GET.get('export')
    branch_name_label = 'All Branches'
    branch_logo = None
    if selected_branch_id != 'ALL':
        b_match = Branch.objects.filter(id=selected_branch_id).first()
        if b_match:
            branch_name_label = b_match.name
            branch_logo = b_match.logo_url

    session_name_label = 'All Sessions'
    if selected_session_id != 'ALL':
        s_match = AcademicSession.objects.filter(id=selected_session_id).first()
        if s_match:
            session_name_label = s_match.name

    if export_type in ('excel', 'pdf'):
        if not has_permission(current_user, 'can_export_reports'):
            messages.error(request, "Access Denied: You do not have permission to export day book statements.")
            return HttpResponse("Access Denied: You do not have permission to export day book statements.", status=403)

    if export_type == 'excel':
        content = export_statement_excel(statement_data, {
            'period_label': period_label,
            'branch_name': branch_name_label,
            'session_name': session_name_label,
            'report_head': active_head,
        })
        resp = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        clean_name = period_label.replace(':', '').replace(' ', '_').replace('/', '-')
        resp['Content-Disposition'] = f'attachment; filename="Day_Book_{clean_name}_{active_head}.xlsx"'
        return resp

    if export_type == 'pdf':
        content = export_statement_pdf(statement_data, {
            'period_label': period_label,
            'branch_name': branch_name_label,
            'session_name': session_name_label,
            'branch_logo': branch_logo,
            'date_str': period_label,
            'report_head': active_head,
        })
        resp = HttpResponse(content, content_type='application/pdf')
        clean_name = period_label.replace(':', '').replace(' ', '_').replace('/', '-')
        resp['Content-Disposition'] = f'attachment; filename="Day_Book_{clean_name}_{active_head}.pdf"'
        return resp

    # JSON Handshake
    if request.GET.get('format') == 'json':
        return JsonResponse({'success': True, **statement_data})

    # Table View Filter: ALL, COLLECTIONS, EXPENSES
    table_tab = request.GET.get('table_tab', 'ALL').upper()
    if table_tab not in ('ALL', 'COLLECTIONS', 'EXPENSES'):
        table_tab = 'ALL'

    context = {
        'active_mode': active_mode,
        'active_head': active_head,
        'daily_date': daily_date,
        'selected_month': selected_month,
        'selected_year': selected_year,
        'custom_start_date': custom_start_date,
        'custom_end_date': custom_end_date,
        'period_label': period_label,
        'table_tab': table_tab,
        'q_col': q_col,
        'q_exp': q_exp,
        'branches': branches,
        'sessions': sessions,
        'selected_branch_id': selected_branch_id,
        'selected_session_id': selected_session_id,
        'summary': statement_data['summary'],
        'collections': filtered_collections,
        'expenses': filtered_expenses,
        'refunds': refunds,
        'total_refunds': total_refunds,
        'refunds_count': refunds_count,
        'years': list(range(local_now.year - 3, local_now.year + 4)),
        'month_names': [(i, calendar.month_name[i+1]) for i in range(12)],
        'today_str': today_str,
        'printed_date': local_now.strftime('%d %B %Y'),
    }

    # HTMX Partial Rendering for Table Swaps
    if request.headers.get('HX-Request'):
        if request.GET.get('table') == 'collections' or request.headers.get('HX-Target') == 'collectionsTableBody':
            return render(request, 'includes/daily_collections_table_partial.html', context)
        if request.GET.get('table') == 'expenses' or request.headers.get('HX-Target') == 'expensesTableBody':
            return render(request, 'includes/daily_expenses_table_partial.html', context)

    return render(request, 'daily_reports.html', context)


# -----------------------------------------------------------------------------
# Staff Operations & User Activity Audit Report View
# -----------------------------------------------------------------------------

def user_report_view(request):
    """
    Renders comprehensive User Activity & Staff Operations Audit Report.
    Audits individual user/staff actions across:
    - Fee Payment Collections (Received By / Initiated By)
    - Center Operational Expenditures (Recorded By)
    - Student Admissions & Enrollments (Enrolled By / Fee Plan Configured By)
    - Fee Concessions & Discounts Authorized (Granted By)
    Supports multi-dimensional filtering by user, branch, session, and date ranges.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not current_user:
        return redirect('login')

    is_dev = (current_user.role == 'DEVELOPER')
    is_owner = (current_user.role == 'CLASS_OWNER')
    can_view = is_dev or is_owner or has_permission(current_user, 'can_view_reports')
    if not can_view:
        messages.error(request, "Access restricted. You do not have permission to view staff audit reports.")
        return redirect('dashboard')

    user_perms = get_user_permissions(current_user)
    is_branch_restricted = (not is_dev and not is_owner and user_perms.get('restricted_to_assigned_branch', False))
    user_branch_id = str(current_user.branch_id) if current_user.branch else None

    # Users List (enforcing Developer hiding & assigned branch isolation)
    users_qs = User.objects.filter(is_active=True).order_by('name')
    if not is_dev:
        users_qs = users_qs.exclude(role='DEVELOPER')
    if is_branch_restricted:
        users_qs = users_qs.filter(branch_id=user_branch_id) if user_branch_id else users_qs.none()
    users_list = list(users_qs)

    selected_user_id = request.GET.get('user_id', 'ALL')
    target_user = None
    if selected_user_id != 'ALL':
        target_qs = User.objects.filter(id=selected_user_id)
        if not is_dev:
            target_qs = target_qs.exclude(role='DEVELOPER')
        if is_branch_restricted:
            target_qs = target_qs.filter(branch_id=user_branch_id) if user_branch_id else target_qs.none()
        target_user = target_qs.first()
        if not target_user:
            selected_user_id = 'ALL'

    # Branch & Session Scopes
    selected_branch_id = request.GET.get('branch_id', 'ALL')
    if is_branch_restricted and user_branch_id:
        selected_branch_id = user_branch_id

    branches = list(Branch.objects.filter(is_active=True).order_by('name'))
    sessions = list(AcademicSession.objects.filter(isActive=True).order_by('-start_date'))
    selected_session_id = request.GET.get('session_id', 'ALL')

    # Date Presets & Range Handling
    preset = request.GET.get('preset', 'this_month')
    today = timezone.localtime(timezone.now()).date()

    start_date_str = request.GET.get('start_date', '')
    end_date_str = request.GET.get('end_date', '')

    if preset == 'today':
        start_date = today
        end_date = today
        period_label = f"Today ({today.strftime('%d %b %Y')})"
    elif preset == 'yesterday':
        yest = today - timedelta(days=1)
        start_date = yest
        end_date = yest
        period_label = f"Yesterday ({yest.strftime('%d %b %Y')})"
    elif preset == 'this_week':
        start_date = today - timedelta(days=today.weekday())
        end_date = today
        period_label = f"This Week ({start_date.strftime('%d %b')} – {end_date.strftime('%d %b %Y')})"
    elif preset == 'this_month':
        start_date = today.replace(day=1)
        end_date = today
        period_label = f"This Month ({start_date.strftime('%B %Y')})"
    elif preset == 'this_session':
        curr_sess = AcademicSession.objects.filter(is_current=True).first()
        if curr_sess:
            start_date = timezone.localtime(curr_sess.start_date).date()
            end_date = timezone.localtime(curr_sess.end_date).date()
            period_label = f"Session: {curr_sess.display_name or curr_sess.name}"
        else:
            start_date = today.replace(month=1, day=1)
            end_date = today
            period_label = f"Current Year {today.year}"
    elif preset == 'all_time':
        start_date = datetime(2020, 1, 1).date()
        end_date = today + timedelta(days=365)
        period_label = "All Time Audit"
    elif preset == 'custom' and start_date_str and end_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            period_label = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')}"
        except Exception:
            start_date = today.replace(day=1)
            end_date = today
            period_label = f"This Month ({start_date.strftime('%B %Y')})"
            preset = 'this_month'
    else:
        start_date = today.replace(day=1)
        end_date = today
        period_label = f"This Month ({start_date.strftime('%B %Y')})"
        preset = 'this_month'

    start_dt = timezone.make_aware(datetime.combine(start_date, datetime.min.time()))
    end_dt = timezone.make_aware(datetime.combine(end_date, datetime.max.time()))
    active_head = normalize_report_head(request.GET.get('head', 'COMBINED'))

    # 1. Query Payments
    p_qs = Payment.objects.filter(payment_date__gte=start_dt, payment_date__lte=end_dt).select_related(
        'student', 'admission', 'branch', 'session', 'received_by', 'created_by'
    ).prefetch_related('extra_charge_allocations__extra_charge__category')
    if selected_user_id != 'ALL':
        p_qs = p_qs.filter(Q(received_by_id=selected_user_id) | Q(created_by_id=selected_user_id))
    if selected_branch_id != 'ALL':
        p_qs = p_qs.filter(branch_id=selected_branch_id)
    if selected_session_id != 'ALL':
        p_qs = p_qs.filter(Q(session_id=selected_session_id) | Q(admission__session_id=selected_session_id))
    p_qs = p_qs.order_by('-payment_date')

    # 2. Query Expenses
    e_qs = Expense.objects.filter(expense_date__gte=start_dt, expense_date__lte=end_dt).select_related(
        'category', 'branch', 'created_by'
    )
    if selected_user_id != 'ALL':
        e_qs = e_qs.filter(created_by_id=selected_user_id)
    if selected_branch_id != 'ALL':
        e_qs = e_qs.filter(branch_id=selected_branch_id)
    if selected_session_id != 'ALL':
        selected_session_obj = AcademicSession.objects.filter(id=selected_session_id).first()
        sess_end_dt = _session_end_dt(selected_session_obj) if selected_session_obj else None
        if selected_session_obj and selected_session_obj.start_date and sess_end_dt:
            e_qs = e_qs.filter(
                expense_date__gte=selected_session_obj.start_date,
                expense_date__lte=sess_end_dt
            )
        else:
            e_qs = e_qs.none()
    e_qs = e_qs.order_by('-expense_date')

    # 3. Query Admissions (enrolled by user / fee plan creator)
    a_qs = StudentAdmission.objects.filter(admission_date__gte=start_dt, admission_date__lte=end_dt).select_related(
        'student', 'branch', 'session', 'fee_plan', 'fee_plan__created_by'
    )
    if selected_user_id != 'ALL':
        a_qs = a_qs.filter(fee_plan__created_by_id=selected_user_id)
    if selected_branch_id != 'ALL':
        a_qs = a_qs.filter(branch_id=selected_branch_id)
    if selected_session_id != 'ALL':
        a_qs = a_qs.filter(session_id=selected_session_id)
    a_qs = a_qs.order_by('-admission_date')

    # 4. Query Discounts
    d_qs = FeeDiscount.objects.filter(approved_date__gte=start_dt, approved_date__lte=end_dt).select_related(
        'fee_plan', 'fee_plan__admission', 'fee_plan__admission__student',
        'fee_plan__admission__branch', 'fee_plan__session', 'created_by'
    )
    if selected_user_id != 'ALL':
        d_qs = d_qs.filter(created_by_id=selected_user_id)
    if selected_branch_id != 'ALL':
        d_qs = d_qs.filter(fee_plan__admission__branch_id=selected_branch_id)
    if selected_session_id != 'ALL':
        d_qs = d_qs.filter(fee_plan__session_id=selected_session_id)
    d_qs = d_qs.order_by('-approved_date')

    # 5. Query Extra Charges & Add-ons Recorded
    ec_qs = StudentExtraCharge.objects.filter(charge_date__gte=start_dt, charge_date__lte=end_dt).select_related(
        'student', 'admission', 'branch', 'session', 'category', 'created_by'
    ).prefetch_related('payment_allocations__payment')
    if selected_user_id != 'ALL':
        ec_qs = ec_qs.filter(created_by_id=selected_user_id)
    if selected_branch_id != 'ALL':
        ec_qs = ec_qs.filter(branch_id=selected_branch_id)
    if selected_session_id != 'ALL':
        ec_qs = ec_qs.filter(Q(session_id=selected_session_id) | Q(admission__session_id=selected_session_id))
    ec_qs = ec_qs.order_by('-charge_date', '-created_at')

    # Aggregations (Head-scoped via _split_payment_by_head)
    filtered_p_pairs = []
    for p in p_qs:
        sp = _split_payment_by_head(p, active_head)
        if sp['matches_head']:
            filtered_p_pairs.append((p, sp))

    active_payments = [p for p, _ in filtered_p_pairs if not p.is_reversed]
    voided_payments = [p for p, _ in filtered_p_pairs if p.is_reversed]
    active_pairs = [(p, sp) for p, sp in filtered_p_pairs if not p.is_reversed]

    tot_collected = sum((sp['effective_amount'] for _, sp in active_pairs), MONEY_ZERO)
    tot_tuition_collected = sum(
        (sp['tuition_amount'] for _, sp in active_pairs if active_head != 'EXTRA'),
        MONEY_ZERO
    )
    tot_extra_collected = sum(
        (sp['extra_amount'] for _, sp in active_pairs if active_head != 'TUITION'),
        MONEY_ZERO
    )
    tot_expenses = sum((e.amount for e in e_qs), MONEY_ZERO)
    net_cash = tot_collected - tot_expenses

    tot_agreed_fees = sum((a.fee_plan.total_fees for a in a_qs if hasattr(a, 'fee_plan') and a.fee_plan), MONEY_ZERO)
    tot_discounts = sum((d.amount for d in d_qs), MONEY_ZERO)

    # Mode breakdown
    mode_counts = {}
    for _, sp in active_pairs:
        p = _
        m = p.payment_mode or 'OTHER'
        if m not in mode_counts:
            mode_counts[m] = {'mode': m, 'count': 0, 'total': MONEY_ZERO}
        mode_counts[m]['count'] += 1
        mode_counts[m]['total'] += sp['effective_amount']
    collections_by_mode = sorted(mode_counts.values(), key=lambda x: x['total'], reverse=True)

    # Category breakdown
    cat_counts = {}
    for e in e_qs:
        c_name = e.category.name if e.category else 'General'
        if c_name not in cat_counts:
            cat_counts[c_name] = {'category': c_name, 'count': 0, 'total': MONEY_ZERO}
        cat_counts[c_name]['count'] += 1
        cat_counts[c_name]['total'] += e.amount
    expenses_by_category = sorted(cat_counts.values(), key=lambda x: x['total'], reverse=True)

    # Serialized Collections
    collections_list = []
    for idx, (p, sp) in enumerate(filtered_p_pairs, 1):
        collections_list.append({
            'index': idx,
            'id': p.id,
            'receipt_number': p.receipt_number,
            'payment_date': p.payment_date.strftime('%d-%b-%Y') if p.payment_date else '',
            'student_name': p.student.full_name if p.student else '—',
            'student_code': p.student.student_code if p.student else '—',
            'roll_number': p.admission.roll_number if p.admission else (p.student.student_code if p.student else '—'),
            'standard': p.admission.standard if p.admission else 'General',
            'branch_name': p.branch.name if p.branch else 'Main Campus',
            'session_name': p.session.display_name if p.session else '',
            'payment_mode': p.payment_mode,
            'amount': float(sp['effective_amount']),
            'total_receipt_amount': float(sp['total_amount']),
            'tuition_amount': float(sp['tuition_amount']),
            'extra_charge_amount': float(sp['extra_amount']),
            'head_type': sp['head_type'],
            'head_label': sp['head_label'],
            'extra_items': sp['extra_items_summary'],
            'status': 'VOIDED' if p.is_reversed else 'ACTIVE',
            'received_by': p.received_by_display,
            'created_by': p.created_by.name if p.created_by else p.received_by_display,
        })

    # Serialized Extra Charges Recorded
    extra_charges_list = []
    tot_extra_billed = MONEY_ZERO
    tot_extra_paid_ec = MONEY_ZERO
    tot_extra_pending_ec = MONEY_ZERO
    for idx, ch in enumerate(ec_qs, 1):
        amt = ch.amount or MONEY_ZERO
        paid = ch.paid_amount or MONEY_ZERO
        pend = max(MONEY_ZERO, amt - paid)
        tot_extra_billed += amt
        tot_extra_paid_ec += paid
        tot_extra_pending_ec += pend
        rec_nums = []
        for alloc in ch.payment_allocations.all():
            if alloc.payment and not alloc.payment.is_reversed:
                rec_nums.append(alloc.payment.receipt_number)
        st_adm = ch.admission
        sess_obj = ch.session or (st_adm.session if st_adm else None)
        extra_charges_list.append({
            'index': idx,
            'id': ch.id,
            'student_id': ch.student_id,
            'charge_date': timezone.localtime(ch.charge_date).strftime('%d-%b-%Y') if ch.charge_date else '',
            'student_code': ch.student.student_code if ch.student else '—',
            'student_name': ch.student.full_name if ch.student else '—',
            'roll_number': st_adm.roll_number if st_adm and st_adm.roll_number else '—',
            'standard': st_adm.standard if st_adm and st_adm.standard else 'General',
            'branch_name': ch.branch.name if ch.branch else 'Main Campus',
            'session_name': (sess_obj.display_name or sess_obj.name) if sess_obj else 'Unassigned',
            'category_name': ch.category.name if ch.category else 'Other',
            'title': ch.title or (ch.category.name if ch.category else 'Extra Charge'),
            'amount': float(amt),
            'paid_amount': float(paid),
            'balance_remaining': float(pend),
            'status': ch.status,
            'receipt_numbers': ', '.join(rec_nums) if rec_nums else ('Direct' if paid > MONEY_ZERO else '—'),
            'created_by': ch.created_by.name if ch.created_by else 'Staff',
        })

    # Serialized Expenses
    expenses_list = []
    for idx, e in enumerate(e_qs, 1):
        expenses_list.append({
            'index': idx,
            'id': e.id,
            'reference_number': e.reference_number or f"EXP-{idx:04d}",
            'expense_date': e.expense_date.strftime('%d-%b-%Y') if e.expense_date else '',
            'category_name': e.category.name if e.category else 'General',
            'description': e.description or '—',
            'vendor': e.vendor or '—',
            'branch_name': e.branch.name if e.branch else 'Main Campus',
            'payment_mode': e.payment_mode,
            'amount': float(e.amount),
            'recorded_by': e.created_by_display,
        })

    # Serialized Admissions
    admissions_list = []
    for idx, a in enumerate(a_qs, 1):
        fp = getattr(a, 'fee_plan', None)
        tot_f = float(fp.total_fees) if fp else 0.0
        dsc_f = float(fp.total_discount) if fp else 0.0
        net_f = float(fp.net_payable) if fp else tot_f
        adm_user = fp.created_by.name if fp and fp.created_by else 'Staff'
        admissions_list.append({
            'index': idx,
            'id': a.id,
            'student_id': a.student.id if a.student else '',
            'student_code': a.student.student_code if a.student else '—',
            'student_name': a.student.full_name if a.student else '—',
            'parent_phone': a.student.parent_phone if a.student else '—',
            'roll_number': a.roll_number or '—',
            'standard': a.standard or '—',
            'branch_name': a.branch.name if a.branch else 'Main Campus',
            'session_name': a.session.name if a.session else '',
            'admission_date': a.admission_date.strftime('%d-%b-%Y') if a.admission_date else '',
            'total_fees': tot_f,
            'total_discount': dsc_f,
            'net_payable': net_f,
            'enrolled_by': adm_user,
        })

    # Serialized Discounts
    discounts_list = []
    for idx, d in enumerate(d_qs, 1):
        std_name = d.fee_plan.admission.student.full_name if d.fee_plan and d.fee_plan.admission and d.fee_plan.admission.student else '—'
        roll_no = d.fee_plan.admission.roll_number if d.fee_plan and d.fee_plan.admission else '—'
        std_val = d.fee_plan.admission.standard if d.fee_plan and d.fee_plan.admission else '—'
        br_name = d.fee_plan.admission.branch.name if d.fee_plan and d.fee_plan.admission and d.fee_plan.admission.branch else '—'
        auth_by = d.created_by.name if d.created_by else 'Class Owner'
        discounts_list.append({
            'index': idx,
            'id': d.id,
            'student_name': std_name,
            'roll_number': roll_no,
            'standard': std_val,
            'branch_name': br_name,
            'reason': d.reason or 'Concession',
            'amount': float(d.amount),
            'granted_date': d.approved_date.strftime('%d-%b-%Y') if d.approved_date else (d.created_at.strftime('%d-%b-%Y') if d.created_at else ''),
            'authorized_by': auth_by,
        })

    branch_label = 'All Branches'
    if selected_branch_id != 'ALL':
        b_obj = Branch.objects.filter(id=selected_branch_id).first()
        if b_obj:
            branch_label = b_obj.name

    session_label = 'All Sessions'
    if selected_session_id != 'ALL':
        s_obj = AcademicSession.objects.filter(id=selected_session_id).first()
        if s_obj:
            session_label = s_obj.name

    user_meta = None
    if target_user:
        user_meta = {
            'id': str(target_user.id),
            'name': target_user.name,
            'username': target_user.username,
            'role': target_user.role,
            'role_display': target_user.get_role_display(),
            'branch_name': target_user.branch.name if target_user.branch else 'All Branches',
            'email': getattr(target_user, 'email', '') or '',
            'phone': getattr(target_user, 'phone', '') or '',
        }

    report_payload = {
        'user': user_meta,
        'period': {
            'label': period_label,
            'preset': preset,
            'start_date': start_date.strftime('%Y-%m-%d'),
            'end_date': end_date.strftime('%Y-%m-%d'),
        },
        'branch_label': branch_label,
        'session_label': session_label,
        'report_head': active_head,
        'summary': {
            'report_head': active_head,
            'total_collected': tot_collected,
            'total_tuition_collected': tot_tuition_collected,
            'total_extra_collected': tot_extra_collected,
            'payments_count': len(active_payments),
            'voided_payments_count': len(voided_payments),
            'total_expenses': tot_expenses,
            'expenses_count': len(e_qs),
            'net_cash': net_cash,
            'admissions_count': len(a_qs),
            'total_agreed_fees': tot_agreed_fees,
            'discounts_count': len(d_qs),
            'total_discounts': tot_discounts,
            'extra_charges_count': len(extra_charges_list),
            'total_extra_billed': tot_extra_billed,
            'total_extra_paid': tot_extra_paid_ec,
            'total_extra_pending': tot_extra_pending_ec,
            'collections_by_mode': collections_by_mode,
            'expenses_by_category': expenses_by_category,
        },
        'collections': collections_list,
        'expenses': expenses_list,
        'admissions': admissions_list,
        'discounts': discounts_list,
        'extra_charges': extra_charges_list,
    }

    # Export handling
    export_type = request.GET.get('export')
    if export_type in ('excel', 'pdf'):
        if not has_permission(current_user, 'can_export_reports'):
            messages.error(request, "Access restricted. You do not have permission to export reports.")
            return redirect('user_report')

        safe_user = (target_user.name if target_user else 'All_Staff').replace(' ', '_')
        safe_date = today.strftime('%Y-%m-%d')

        if export_type == 'excel':
            xlsx_content = export_user_report_excel(report_payload, {'branch_label': branch_label, 'session_label': session_label, 'report_head': active_head})
            response = HttpResponse(
                xlsx_content,
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="User_Activity_{safe_user}_{safe_date}.xlsx"'
            return response

        if export_type == 'pdf':
            pdf_content = export_user_report_pdf(report_payload, {'branch_label': branch_label, 'session_label': session_label, 'report_head': active_head})
            response = HttpResponse(pdf_content, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="User_Activity_{safe_user}_{safe_date}.pdf"'
            return response

    context = {
        'report': report_payload,
        'users_list': users_list,
        'branches': branches,
        'sessions': sessions,
        'selected_user_id': selected_user_id,
        'selected_branch_id': selected_branch_id,
        'selected_session_id': selected_session_id,
        'active_head': active_head,
        'preset': preset,
        'start_date_str': start_date.strftime('%Y-%m-%d'),
        'end_date_str': end_date.strftime('%Y-%m-%d'),
        'active_tab': request.GET.get('tab', 'COLLECTIONS'),
        'is_branch_restricted': is_branch_restricted,
        'target_user': target_user,
        'printed_date': timezone.localtime().strftime('%d %B %Y'),
    }
    return render(request, 'user_report.html', context)

def api_reports_statement_view(request):
    """API endpoint for /api/reports/statement/ matching React backend."""
    request.GET = request.GET.copy()
    request.GET['format'] = 'json'
    return daily_reports_view(request)


def api_session_audit_view(request):
    """API endpoint for /api/reports/session-audit/ matching React backend."""
    request.GET = request.GET.copy()
    request.GET['tab'] = 'SESSION_AUDIT'
    request.GET['format'] = 'json'
    return financial_reports_view(request)


def api_payment_modes_view(request):
    """API endpoint for /api/reports/payment-modes-summary/ matching React backend."""
    request.GET = request.GET.copy()
    request.GET['tab'] = 'PAYMENT_MODES'
    request.GET['format'] = 'json'
    return financial_reports_view(request)


def api_expense_categories_view(request):
    """API endpoint for /api/reports/expense-categories-summary/ matching React backend."""
    request.GET = request.GET.copy()
    request.GET['tab'] = 'EXPENSE_CATEGORIES'
    request.GET['format'] = 'json'
    return financial_reports_view(request)


def branches_list_view(request):
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not (current_user and (current_user.is_class_owner or current_user.is_developer)):
        messages.error(request, "Access Denied: Only Class Owners and Developers can configure branches.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create':
            name = request.POST.get('name', '').strip()[:150]
            class_name = (request.POST.get('class_name', '').strip()[:200]) or None
            code = request.POST.get('code', '').strip().upper()[:50]
            contact_person = request.POST.get('contact_person', '').strip()[:150]
            phone = request.POST.get('phone', '').strip()[:50]
            email = (request.POST.get('email', '').strip()[:150]) or None
            tagline = (request.POST.get('tagline', '').strip()[:255]) or None
            address = request.POST.get('address', '').strip()

            if not name or not code:
                messages.error(request, "Branch Name and Branch Code are required.")
                return redirect('branches_list')

            if Branch.objects.filter(Q(code=code) | Q(name__iexact=name)).exists():
                messages.error(request, f"A branch with name '{name}' or code '{code}' already exists.")
                return redirect('branches_list')

            logo_url = None
            if request.FILES.get('logo'):
                try:
                    logo_url, _ = _save_validated_image_upload(
                        request.FILES['logo'],
                        subdir='photos',
                        filename_prefix='logo-branch',
                        allowed_exts=ALLOWED_LOGO_EXTS,
                        max_bytes=5 * 1024 * 1024,
                        max_dim=1024,
                        generate_thumb=False,
                    )
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('branches_list')

            try:
                with transaction.atomic():
                    branch = Branch.objects.create(
                        name=name,
                        class_name=class_name,
                        code=code,
                        contact_person=contact_person or None,
                        phone=phone or None,
                        email=email,
                        tagline=tagline,
                        address=address or None,
                        logo_url=logo_url,
                        is_active=True,
                    )
            except IntegrityError:
                _delete_media_file_by_url(logo_url, defer_commit=False)
                messages.error(request, f"Branch name '{name}' or code '{code}' conflicts with an existing branch.")
                return redirect('branches_list')
            invalidate_global_context_cache()
            messages.success(request, f"Branch '{branch.name}' created successfully.")
            return redirect('branches_list')

        elif action == 'update':
            branch_id = request.POST.get('branch_id')
            branch = get_object_or_404(Branch, id=branch_id)
            new_name = request.POST.get('name', '').strip()[:150]
            new_class_name = (request.POST.get('class_name', '').strip()[:200]) or None
            new_code = request.POST.get('code', '').strip().upper()[:50]
            if not new_name or not new_code:
                messages.error(request, "Branch Name and Branch Code cannot be empty.")
                return redirect('branches_list')
            if Branch.objects.filter(Q(code=new_code) | Q(name__iexact=new_name)).exclude(id=branch.id).exists():
                messages.error(request, f"Another branch already uses name '{new_name}' or code '{new_code}'.")
                return redirect('branches_list')

            branch.name = new_name
            branch.class_name = new_class_name
            branch.code = new_code
            branch.contact_person = (request.POST.get('contact_person', '').strip()[:150]) or None
            branch.phone = (request.POST.get('phone', '').strip()[:50]) or None
            branch.email = (request.POST.get('email', '').strip()[:150]) or None
            branch.tagline = (request.POST.get('tagline', '').strip()[:255]) or None
            branch.address = request.POST.get('address', '').strip() or None

            old_logo_url = branch.logo_url
            if request.FILES.get('logo'):
                try:
                    new_logo_url, _ = _save_validated_image_upload(
                        request.FILES['logo'],
                        subdir='photos',
                        filename_prefix='logo-branch',
                        allowed_exts=ALLOWED_LOGO_EXTS,
                        max_bytes=5 * 1024 * 1024,
                        max_dim=1024,
                        generate_thumb=False,
                    )
                    branch.logo_url = new_logo_url
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect('branches_list')
            elif request.POST.get('remove_logo') == '1':
                branch.logo_url = None

            try:
                with transaction.atomic():
                    branch.save()
            except IntegrityError:
                messages.error(request, f"Branch name '{new_name}' or code '{new_code}' conflicts with an existing branch.")
                return redirect('branches_list')
            if (request.FILES.get('logo') or request.POST.get('remove_logo') == '1') and old_logo_url:
                _delete_media_file_by_url(old_logo_url, defer_commit=False)
            invalidate_global_context_cache()
            messages.success(request, f"Branch '{branch.name}' updated successfully.")
            return redirect('branches_list')

        elif action == 'toggle_status':
            branch_id = request.POST.get('branch_id')
            branch = get_object_or_404(Branch, id=branch_id)
            branch.is_active = not branch.is_active
            branch.save()
            invalidate_global_context_cache()
            messages.success(request, f"Branch '{branch.name}' status set to {'Active' if branch.is_active else 'Disabled'}.")
            return redirect('branches_list')

    branches = list(Branch.objects.annotate(
        students_count=Count('admissions', filter=Q(admissions__is_active=True))
    ).order_by('name'))
    branches_data = []
    total_branch_students = 0
    active_branches_count = 0

    for b in branches:
        st_count = b.students_count
        total_branch_students += st_count
        if b.is_active:
            active_branches_count += 1
        branches_data.append({
            'branch': b,
            'students_count': st_count,
        })

    context = {
        'branches_data': branches_data,
        'active_branches_count': active_branches_count,
        'total_branch_students': total_branch_students,
    }
    return render(request, 'branches.html', context)


def check_academic_session_overlap(start_d, end_d, exclude_session_id=None):
    """
    Checks if [start_d, end_d] overlaps with any existing active AcademicSession.
    Two date intervals [S1, E1] and [S2, E2] overlap if: S1 <= E2 and E1 >= S2.
    Returns (has_overlap, list_of_overlapping_sessions)
    """
    qs = AcademicSession.objects.filter(isActive=True)
    if exclude_session_id:
        qs = qs.exclude(id=exclude_session_id)

    overlapping = []
    for other in qs:
        o_start = timezone.localtime(other.start_date).date() if timezone.is_aware(other.start_date) else other.start_date.date()
        o_end = timezone.localtime(other.end_date).date() if timezone.is_aware(other.end_date) else other.end_date.date()
        if start_d <= o_end and end_d >= o_start:
            overlapping.append({
                'session': other,
                'start_date': o_start,
                'end_date': o_end,
                'name': other.display_name or other.name,
            })
    return bool(overlapping), overlapping


def sessions_list_view(request):
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_manage_sessions'):
        messages.error(request, "Access Denied: You do not have permission to manage academic sessions.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create':
            name = request.POST.get('name', '').strip()[:50]
            display_name = request.POST.get('display_name', '').strip()[:150]
            start_date_str = request.POST.get('start_date', '').strip()
            end_date_str = request.POST.get('end_date', '').strip()
            is_current = request.POST.get('is_current') == 'on'

            if not name:
                messages.error(request, "Session code / key is required (e.g. 2026-27).")
                return redirect('sessions_list')

            if AcademicSession.objects.filter(name__iexact=name).exists():
                messages.error(request, f"Academic session code '{name}' already exists. Please choose a unique code.")
                return redirect('sessions_list')

            if not start_date_str or not end_date_str:
                messages.error(request, "Both Start Date and End Date are required.")
                return redirect('sessions_list')

            try:
                start_d = datetime.strptime(start_date_str, "%Y-%m-%d").date()
                end_d = datetime.strptime(end_date_str, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                messages.error(request, "Invalid date format. Please select valid dates.")
                return redirect('sessions_list')

            if start_d >= end_d:
                messages.error(request, "Invalid date range: Start Date must be strictly before End Date.")
                return redirect('sessions_list')

            has_overlap, overlaps = check_academic_session_overlap(start_d, end_d)
            if has_overlap:
                conflict_details = ", ".join([
                    f"'{o['name']}' ({o['start_date'].strftime('%d %b %Y')} to {o['end_date'].strftime('%d %b %Y')})"
                    for o in overlaps
                ])
                messages.error(
                    request,
                    f"Date overlap error: The selected range ({start_d.strftime('%d %b %Y')} to {end_d.strftime('%d %b %Y')}) "
                    f"overlaps with existing active session(s): {conflict_details}. Academic sessions cannot have overlapping dates."
                )
                return redirect('sessions_list')

            start_dt = timezone.make_aware(datetime.combine(start_d, datetime.min.time()))
            end_dt = timezone.make_aware(datetime.combine(end_d, datetime.max.time().replace(microsecond=0)))

            try:
                with transaction.atomic():
                    if is_current:
                        AcademicSession.objects.filter(is_current=True).update(is_current=False)
                    session = AcademicSession.objects.create(
                        name=name,
                        display_name=display_name or f"Academic Year {name}"[:150],
                        start_date=start_dt,
                        end_date=end_dt,
                        is_current=is_current,
                        isActive=True,
                    )
            except IntegrityError:
                messages.error(request, f"Academic session code '{name}' already exists.")
                return redirect('sessions_list')
            invalidate_global_context_cache()
            if is_current:
                request.session['selected_session_id'] = str(session.id)
            messages.success(request, f"Academic session '{session.display_name}' created successfully.")
            return redirect('sessions_list')

        elif action == 'update':
            session_id = request.POST.get('session_id')
            session = get_object_or_404(AcademicSession, id=session_id)
            name = request.POST.get('name', '').strip()[:50]
            display_name = request.POST.get('display_name', '').strip()[:150]
            start_date_str = request.POST.get('start_date', '').strip()
            end_date_str = request.POST.get('end_date', '').strip()
            is_current = request.POST.get('is_current') == 'on'

            if not name:
                messages.error(request, "Session code / key is required.")
                return redirect('sessions_list')

            if AcademicSession.objects.filter(name__iexact=name).exclude(id=session.id).exists():
                messages.error(request, f"Academic session code '{name}' is already in use by another session.")
                return redirect('sessions_list')

            if not start_date_str or not end_date_str:
                messages.error(request, "Both Start Date and End Date are required.")
                return redirect('sessions_list')

            try:
                start_d = datetime.strptime(start_date_str, "%Y-%m-%d").date()
                end_d = datetime.strptime(end_date_str, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                messages.error(request, "Invalid date format. Please select valid dates.")
                return redirect('sessions_list')

            if start_d >= end_d:
                messages.error(request, "Invalid date range: Start Date must be strictly before End Date.")
                return redirect('sessions_list')

            has_overlap, overlaps = check_academic_session_overlap(start_d, end_d, exclude_session_id=session.id)
            if has_overlap:
                conflict_details = ", ".join([
                    f"'{o['name']}' ({o['start_date'].strftime('%d %b %Y')} to {o['end_date'].strftime('%d %b %Y')})"
                    for o in overlaps
                ])
                messages.error(
                    request,
                    f"Date overlap error: The selected range ({start_d.strftime('%d %b %Y')} to {end_d.strftime('%d %b %Y')}) "
                    f"overlaps with existing active session(s): {conflict_details}. Academic sessions cannot have overlapping dates."
                )
                return redirect('sessions_list')

            start_dt = timezone.make_aware(datetime.combine(start_d, datetime.min.time()))
            end_dt = timezone.make_aware(datetime.combine(end_d, datetime.max.time().replace(microsecond=0)))

            try:
                with transaction.atomic():
                    session = AcademicSession.objects.select_for_update().get(id=session.id)
                    session.name = name
                    session.display_name = display_name or f"Academic Year {name}"[:150]
                    session.start_date = start_dt
                    session.end_date = end_dt

                    if is_current and not session.is_current:
                        AcademicSession.objects.filter(is_current=True).update(is_current=False)
                        session.is_current = True
                    elif not is_current and session.is_current:
                        session.is_current = False

                    session.save()
            except IntegrityError:
                messages.error(request, f"Academic session code '{name}' is already in use.")
                return redirect('sessions_list')
            if is_current:
                request.session['selected_session_id'] = str(session.id)
            invalidate_global_context_cache()
            messages.success(request, f"Academic session '{session.display_name}' updated successfully.")
            return redirect('sessions_list')

        elif action == 'set_current':
            session_id = request.POST.get('session_id')
            session = get_object_or_404(AcademicSession, id=session_id)
            with transaction.atomic():
                AcademicSession.objects.filter(is_current=True).update(is_current=False)
                session.is_current = True
                session.save(update_fields=['is_current'])
            invalidate_global_context_cache()
            request.session['selected_session_id'] = str(session.id)
            messages.success(request, f"Active academic session switched to '{session.display_name}'.")
            return redirect('sessions_list')

        elif action == 'toggle_status':
            session_id = request.POST.get('session_id')
            session = get_object_or_404(AcademicSession, id=session_id)

            if not session.isActive:
                s_start = timezone.localtime(session.start_date).date() if timezone.is_aware(session.start_date) else session.start_date.date()
                s_end = timezone.localtime(session.end_date).date() if timezone.is_aware(session.end_date) else session.end_date.date()
                has_overlap, overlaps = check_academic_session_overlap(s_start, s_end, exclude_session_id=session.id)
                if has_overlap:
                    conflict_details = ", ".join([
                        f"'{o['name']}' ({o['start_date'].strftime('%d %b %Y')} to {o['end_date'].strftime('%d %b %Y')})"
                        for o in overlaps
                    ])
                    messages.error(
                        request,
                        f"Cannot activate session '{session.display_name or session.name}': Its date range "
                        f"({s_start.strftime('%d %b %Y')} to {s_end.strftime('%d %b %Y')}) overlaps with active session(s): {conflict_details}. "
                        f"Please edit the dates before activating."
                    )
                    return redirect('sessions_list')

            session.isActive = not session.isActive
            session.save()
            invalidate_global_context_cache()
            status_text = "activated" if session.isActive else "deactivated"
            messages.success(request, f"Academic session '{session.display_name or session.name}' {status_text} successfully.")
            return redirect('sessions_list')

        elif action == 'delete':
            session_id = request.POST.get('session_id')
            session = get_object_or_404(AcademicSession, id=session_id)
            if session.is_current:
                messages.error(request, "Cannot delete the currently active operational session. Switch active session first.")
                return redirect('sessions_list')

            st_count = StudentAdmission.objects.filter(session=session).count()
            if st_count > 0:
                messages.error(request, f"Cannot delete session '{session.display_name}': It has {st_count} enrolled students. Sessions with student records cannot be deleted.")
                return redirect('sessions_list')

            disp = session.display_name or session.name
            try:
                with transaction.atomic():
                    session.delete()
            except (RestrictedError, ProtectedError, IntegrityError):
                messages.error(
                    request,
                    f"Cannot delete session '{disp}': Financial payments, fee plans, or prior dues remain linked to this session. Deactivate it instead."
                )
                return redirect('sessions_list')
            invalidate_global_context_cache()
            messages.success(request, f"Academic session '{disp}' deleted successfully.")
            return redirect('sessions_list')

    sessions = list(AcademicSession.objects.annotate(
        students_count=Count('admissions', filter=Q(admissions__is_active=True))
    ).order_by('-start_date'))
    sessions_data = []
    current_session = None
    current_session_students = 0

    # Calculate date overlaps among all sessions for conflict flagging
    conflicting_session_ids = set()
    conflict_map = {}
    for i, s1 in enumerate(sessions):
        if not s1.isActive:
            continue
        s1_start = timezone.localtime(s1.start_date).date() if timezone.is_aware(s1.start_date) else s1.start_date.date()
        s1_end = timezone.localtime(s1.end_date).date() if timezone.is_aware(s1.end_date) else s1.end_date.date()
        for j, s2 in enumerate(sessions):
            if i == j or not s2.isActive:
                continue
            s2_start = timezone.localtime(s2.start_date).date() if timezone.is_aware(s2.start_date) else s2.start_date.date()
            s2_end = timezone.localtime(s2.end_date).date() if timezone.is_aware(s2.end_date) else s2.end_date.date()
            if s1_start <= s2_end and s1_end >= s2_start:
                conflicting_session_ids.add(s1.id)
                if s1.id not in conflict_map:
                    conflict_map[s1.id] = []
                conflict_map[s1.id].append(s2.display_name or s2.name)

    for s in sessions:
        st_count = s.students_count
        if s.is_current:
            current_session = s
            current_session_students = st_count
        sessions_data.append({
            'session': s,
            'students_count': st_count,
            'has_overlap_conflict': s.id in conflicting_session_ids,
            'conflicting_with': ", ".join(conflict_map.get(s.id, [])),
        })

    # Structured list for safe json_script template serialization
    sessions_list_json = [
        {
            'id': str(s.id),
            'name': s.name,
            'displayName': s.display_name or s.name,
            'startDate': timezone.localtime(s.start_date).strftime('%Y-%m-%d') if timezone.is_aware(s.start_date) else s.start_date.strftime('%Y-%m-%d'),
            'endDate': timezone.localtime(s.end_date).strftime('%Y-%m-%d') if timezone.is_aware(s.end_date) else s.end_date.strftime('%Y-%m-%d'),
            'startDateFormatted': timezone.localtime(s.start_date).strftime('%d %b %Y') if timezone.is_aware(s.start_date) else s.start_date.strftime('%d %b %Y'),
            'endDateFormatted': timezone.localtime(s.end_date).strftime('%d %b %Y') if timezone.is_aware(s.end_date) else s.end_date.strftime('%d %b %Y'),
            'isActive': s.isActive,
            'isCurrent': s.is_current,
        }
        for s in sessions
    ]

    context = {
        'sessions_data': sessions_data,
        'current_session': current_session,
        'current_session_students': current_session_students,
        'sessions_list_json': sessions_list_json,
        'total_conflicts_count': len(conflicting_session_ids),
    }
    return render(request, 'sessions.html', context)


def _parse_safe_int(raw_val, default=0, min_val=None, max_val=None):
    """Safely parse integer query/form values with optional clamping."""
    try:
        parsed = int(str(raw_val).strip()) if raw_val not in (None, '') else default
    except (ValueError, TypeError):
        return default
    if min_val is not None:
        parsed = max(min_val, parsed)
    if max_val is not None:
        parsed = min(max_val, parsed)
    return parsed


def _resolve_safe_backup_filepath(backups_dir: str, raw_name: str):
    """Resolve a single-filename backup path strictly inside backups_dir."""
    safe_name = os.path.basename(str(raw_name or '').strip())
    if not safe_name or safe_name in ('.', '..'):
        return '', ''
    real_base = os.path.realpath(backups_dir)
    real_target = os.path.realpath(os.path.join(real_base, safe_name))
    if os.path.commonpath([real_base, real_target]) != real_base or real_target == real_base:
        return safe_name, ''
    return safe_name, real_target


def backup_manage_view(request):
    """
    Backup & Data Restore Management matching React BackupPage.tsx.
    Provides storage telemetry, one-click full backup snapshot (.zip),
    external backup file upload & restore, local snapshot restore,
    direct download, and snapshot deletion with pre-restore safety snapshots.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not has_permission(current_user, 'can_access_backup'):
        messages.error(request, "Access Denied: You do not have permission to access Backup & Restore.")
        return redirect('dashboard')

    paths = get_storage_paths()

    # Handle Downloads via ?download=<filename>
    download_file = request.GET.get('download')
    if download_file:
        safe_name, file_path = _resolve_safe_backup_filepath(paths['backups_dir'], download_file)
        if file_path and os.path.isfile(file_path):
            return FileResponse(open(file_path, 'rb'), as_attachment=True, filename=safe_name)
        messages.error(request, f"Backup file '{safe_name}' not found on disk.")
        return redirect('backup_manage')

    # Handle Actions
    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'create':
            try:
                b = create_full_backup_snapshot()
                media_msg = f"{b['photosCount']} photos & {b['attachmentsCount']} vouchers"
                if b.get('otherMediaCount', 0) > 0:
                    media_msg += f" & {b['otherMediaCount']} other media"
                messages.success(
                    request,
                    f"Full backup '{b['fileName']}' ({format_bytes(b['sizeBytes'])}) created! "
                    f"Bundled database with {media_msg} (total {b['totalMediaCount']} media files)."
                )
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'message': 'Backup created successfully', 'backup': b})
            except Exception as e:
                messages.error(request, f"Failed to create backup: {str(e)}")
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': False, 'error': str(e)}, status=500)
            return redirect('backup_manage')

        elif action == 'restore_local':
            file_name = request.POST.get('file_name', '').strip()
            safe_name, file_path = _resolve_safe_backup_filepath(paths['backups_dir'], file_name)
            if not safe_name or not file_path or not os.path.isfile(file_path):
                messages.error(request, "Please select a valid backup snapshot to restore.")
                return redirect('backup_manage')
            try:
                res = execute_restore_from_file(file_path, safe_name)
                messages.success(request, res['message'])
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, **res})
            except Exception as e:
                messages.error(request, f"Restore failed: {str(e)}")
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': False, 'error': str(e)}, status=500)
            return redirect('backup_manage')

        elif action == 'upload_restore':
            if not request.FILES.get('backup_file'):
                messages.error(request, "No backup file uploaded. Please select a .zip, .db, or .dump file.")
                return redirect('backup_manage')
            uploaded_file = request.FILES['backup_file']
            max_upload_bytes = getattr(settings, 'BACKUP_MAX_UPLOAD_BYTES', 512 * 1024 * 1024)
            if uploaded_file.size > max_upload_bytes:
                messages.error(request, f"Backup file exceeds the {max_upload_bytes // (1024 * 1024)} MB safety limit.")
                return redirect('backup_manage')
            ext = os.path.splitext(uploaded_file.name)[1].lower()
            if ext not in ('.zip', '.db', '.dump'):
                messages.error(request, "Only .zip (Full Backup), .db, or .dump (Database Snapshot) files can be restored.")
                return redirect('backup_manage')

            timestamp = timezone.localtime().strftime('%Y-%m-%dT%H-%M-%S')
            permanent_name = f"sutawane-uploaded-{timestamp}{ext}"
            permanent_path = os.path.join(paths['backups_dir'], permanent_name)

            try:
                with open(permanent_path, 'wb') as dest:
                    for chunk in uploaded_file.chunks():
                        dest.write(chunk)

                res = execute_restore_from_file(permanent_path, uploaded_file.name)
                messages.success(request, f"Uploaded backup restored successfully! {res['message']}")
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'uploadedFileName': permanent_name, **res})
            except Exception as e:
                if os.path.exists(permanent_path):
                    try:
                        os.remove(permanent_path)
                    except Exception:
                        pass
                messages.error(request, f"Upload restore failed: {str(e)}")
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': False, 'error': str(e)}, status=500)
            return redirect('backup_manage')

        elif action == 'delete':
            file_name = request.POST.get('file_name', '').strip()
            if not file_name:
                messages.error(request, "Snapshot filename is required for deletion.")
                return redirect('backup_manage')
            try:
                delete_backup(file_name)
                messages.success(request, f"Backup snapshot '{os.path.basename(file_name)}' removed from disk.")
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'message': f"Backup snapshot '{file_name}' removed."})
            except Exception as e:
                messages.error(request, f"Failed to remove backup: {str(e)}")
                if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': False, 'error': str(e)}, status=500)
            return redirect('backup_manage')

    # GET Request Handling
    data = list_backups()

    if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
        return JsonResponse({'success': True, **data})

    context = {
        'stats': data['stats'],
        'backups': data['backups'],
    }
    return render(request, 'backup.html', context)


# -----------------------------------------------------------------------------
# Backup REST API Endpoints (100% React Client Parity)
# -----------------------------------------------------------------------------

def api_backup_list_view(request):
    """GET /api/backup/ - Lists all existing backups & storage stats matching React."""
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not (can_manage_system(request) or has_permission(current_user, 'can_access_backup')):
        return JsonResponse({'error': 'You do not have permission to view backups.'}, status=403)
    data = list_backups()
    return JsonResponse({'success': True, **data})


@require_POST
def api_backup_create_view(request):
    """POST /api/backup/create/ - Creates a full backup snapshot (.zip)."""
    if not can_manage_system(request):
        return JsonResponse({'error': 'You do not have permission to create backups.'}, status=403)
    try:
        backup = create_full_backup_snapshot()
        return JsonResponse({
            'success': True,
            'message': 'Full backup archive created successfully including database and media files.',
            'backup': backup,
        }, status=201)
    except Exception as e:
        return JsonResponse({'error': 'Failed to create complete backup archive', 'details': str(e)}, status=500)


def api_backup_download_view(request, file_name):
    """GET /api/backup/<file_name>/download/ - Streams backup file directly."""
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not (can_manage_system(request) or has_permission(current_user, 'can_access_backup')):
        return JsonResponse({'error': 'You do not have permission to download backups.'}, status=403)
    paths = get_storage_paths()
    safe_name, file_path = _resolve_safe_backup_filepath(paths['backups_dir'], file_name)
    if not file_path or not os.path.isfile(file_path):
        return JsonResponse({'error': 'Requested backup file does not exist'}, status=404)
    return FileResponse(open(file_path, 'rb'), as_attachment=True, filename=safe_name)


@require_POST
def api_backup_restore_local_view(request):
    """POST /api/backup/restore-local/ - Restores data from existing local snapshot."""
    if not can_manage_system(request):
        return JsonResponse({'error': 'You do not have permission to restore backups.'}, status=403)
    try:
        body = {}
        if request.body:
            try:
                body = json.loads(request.body)
            except Exception:
                pass
        file_name = body.get('fileName') or request.POST.get('fileName')
        if not file_name:
            return JsonResponse({'error': 'Backup fileName is required for local restore'}, status=400)

        paths = get_storage_paths()
        safe_name, file_path = _resolve_safe_backup_filepath(paths['backups_dir'], file_name)
        if not file_path or not os.path.isfile(file_path):
            return JsonResponse({'error': f"Backup snapshot '{safe_name}' not found in storage."}, status=404)

        result = execute_restore_from_file(file_path, safe_name)
        return JsonResponse({'success': True, **result})
    except Exception as e:
        return JsonResponse({'error': 'Failed to restore backup snapshot', 'details': str(e)}, status=500)


@require_POST
def api_backup_upload_restore_view(request):
    """POST /api/backup/upload-restore/ - Uploads and restores an external backup file."""
    if not can_manage_system(request):
        return JsonResponse({'error': 'You do not have permission to restore backups.'}, status=403)
    try:
        uploaded_file = request.FILES.get('backupFile') or request.FILES.get('backup_file')
        if not uploaded_file:
            return JsonResponse({'error': 'No backup file uploaded. Please select a .zip, .db, or .dump file.'}, status=400)
        max_upload_bytes = getattr(settings, 'BACKUP_MAX_UPLOAD_BYTES', 512 * 1024 * 1024)
        if uploaded_file.size > max_upload_bytes:
            return JsonResponse({'error': f'Backup file exceeds the {max_upload_bytes // (1024 * 1024)} MB safety limit.'}, status=400)

        paths = get_storage_paths()
        ext = os.path.splitext(uploaded_file.name)[1].lower()
        if ext not in ('.zip', '.db', '.dump'):
            return JsonResponse({'error': 'Only .zip (Full Backup), .db, or .dump (Database Snapshot) files are accepted for restore'}, status=400)

        timestamp = timezone.localtime().strftime('%Y-%m-%dT%H-%M-%S')
        permanent_name = f"sutawane-uploaded-{timestamp}{ext}"
        permanent_path = os.path.join(paths['backups_dir'], permanent_name)

        try:
            with open(permanent_path, 'wb') as dest:
                for chunk in uploaded_file.chunks():
                    dest.write(chunk)

            result = execute_restore_from_file(permanent_path, uploaded_file.name)
            return JsonResponse({'success': True, 'uploadedFileName': permanent_name, **result})
        except Exception as exc:
            if os.path.exists(permanent_path):
                try:
                    os.remove(permanent_path)
                except Exception:
                    pass
            raise exc
    except Exception as e:
        return JsonResponse({'error': 'Failed to process uploaded backup file', 'details': str(e)}, status=500)


@require_http_methods(["DELETE", "POST"])
def api_backup_delete_view(request, file_name):
    """DELETE /api/backup/<file_name>/ - Deletes a backup snapshot from disk."""
    if not can_manage_system(request):
        return JsonResponse({'error': 'You do not have permission to delete backups.'}, status=403)
    try:
        safe_name = delete_backup(file_name)
        return JsonResponse({'success': True, 'message': f"Backup snapshot '{safe_name}' removed."})
    except FileNotFoundError:
        return JsonResponse({'error': 'Backup file not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': 'Failed to delete backup file', 'details': str(e)}, status=500)


# -----------------------------------------------------------------------------
# Institute Settings & Master Branding Management
# -----------------------------------------------------------------------------

def get_institute_settings_dict(include_secrets: bool = False):
    """Returns dictionary of all system settings with robust fallbacks from RAM cache."""
    settings_map = get_cached_settings_dict()
    res = {
        'institute_name': settings_map.get('institute_name', 'Sutawane Classes Vaijapur'),
        'tagline': settings_map.get('tagline', 'Excellence in Coaching & Board Preparations'),
        'phone': settings_map.get('phone', '+91 98814 65883'),
        'email': settings_map.get('email', 'contact@sutawaneclasses.com'),
        'address': settings_map.get('address', 'Ladgaon Road, Niwara Nagari, Near Dongare Hospital'),
        'address_line_2': settings_map.get('address_line_2', 'Niwara Nagari, Near Dongare Hospital, Vaijapur'),
        'city': settings_map.get('city', 'Vaijapur'),
        'taluka': settings_map.get('taluka', 'Vaijapur'),
        'district': settings_map.get('district', 'Chhatrapati Sambhajinagar'),
        'state': settings_map.get('state', 'Maharashtra'),
        'pincode': settings_map.get('pincode', '423701'),
        'website': settings_map.get('website', 'www.sutawaneclasses.com'),
        'receipt_footer': settings_map.get('receipt_footer', 'Fees once paid are non-refundable. Receipts must be preserved.'),
        'receipt_prefix': settings_map.get('receipt_prefix', 'SC'),
        'receipt_signatory': settings_map.get('receipt_signatory', 'Director / Accounts Officer'),
        'bank_beneficiary_name': settings_map.get('bank_beneficiary_name', 'Sutawane Classes'),
        'bank_name': settings_map.get('bank_name', 'State Bank of India'),
        'bank_account_no': settings_map.get('bank_account_no', '398201938472'),
        'bank_ifsc': settings_map.get('bank_ifsc', 'SBIN0001234'),
        'bank_branch': settings_map.get('bank_branch', 'Vaijapur Main Branch'),
        'upi_id': settings_map.get('upi_id', 'sutawaneclasses@sbi'),
        'whatsapp_enabled': settings_map.get('whatsapp_enabled', 'true'),
        'whatsapp_provider': settings_map.get('whatsapp_provider', 'LOCAL_WHATSAPP'),
        'whatsapp_mode': settings_map.get('whatsapp_mode', 'both'),
        'whatsapp_endpoint': settings_map.get('whatsapp_endpoint', 'http://localhost:3000/send'),
        'whatsapp_sender_phone': settings_map.get('whatsapp_sender_phone', '+91 7776824564'),
        'whatsapp_receipt_auto': settings_map.get('whatsapp_receipt_auto', 'true'),
        'whatsapp_reminder_auto': settings_map.get('whatsapp_reminder_auto', 'true'),
        'whatsapp_admission_auto': settings_map.get('whatsapp_admission_auto', 'true'),
        'logo_url': settings_map.get('logo_url') or '',
    }
    res.update(settings_map)
    # Ensure obsolete port 8000 is always corrected to active local bridge port 3000
    if ':8000' in str(res.get('whatsapp_endpoint', '')):
        res['whatsapp_endpoint'] = res['whatsapp_endpoint'].replace(':8000', ':3000')
    if not include_secrets:
        return sanitize_settings_for_context(res)
    return res


def save_master_logo(file_obj):
    """
    Saves a validated raster master logo image to media/photos/ and updates SystemSetting.
    Rejects SVG/invalid files and safely removes old uploaded logo from disk.
    """
    logo_url, _ = _save_validated_image_upload(
        file_obj,
        subdir='photos',
        filename_prefix='logo-master',
        allowed_exts=ALLOWED_LOGO_EXTS,
        max_bytes=5 * 1024 * 1024,
        max_dim=1024,
        generate_thumb=False,
    )

    old_setting = SystemSetting.objects.filter(key='logo_url').first()
    old_val = old_setting.value if old_setting and old_setting.value else None

    SystemSetting.objects.update_or_create(
        key='logo_url',
        defaults={'value': logo_url}
    )
    if old_val and ('/media/photos/' in old_val or '/api/uploads/photos/' in old_val):
        _delete_media_file_by_url(f"/media/photos/{os.path.basename(old_val)}", defer_commit=False)
    invalidate_global_context_cache()
    return logo_url


def remove_master_logo():
    """Removes current master logo from disk and clears SystemSetting."""
    old_setting = SystemSetting.objects.filter(key='logo_url').first()
    old_val = old_setting.value if old_setting and old_setting.value else None

    SystemSetting.objects.update_or_create(
        key='logo_url',
        defaults={'value': ''}
    )
    if old_val and ('/media/photos/' in old_val or '/api/uploads/photos/' in old_val):
        _delete_media_file_by_url(f"/media/photos/{os.path.basename(old_val)}", defer_commit=False)
    invalidate_global_context_cache()


def settings_manage_view(request):
    """
    Central Institute Settings & Master Branding View matching React SettingsPage.tsx.
    Manages central coaching branding, logo, receipt templates, organization profile,
    and user roles & permissions for Class Owners and Developers.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not current_user:
        return redirect('login')

    if not has_permission(current_user, 'can_access_settings'):
        messages.error(request, "Access Denied: You do not have permission to access Settings.")
        return redirect('dashboard')

    is_admin = bool(current_user.is_class_owner or current_user.is_developer)
    settings_dict = get_institute_settings_dict(include_secrets=False)
    settings_dict['whatsapp_meta_webhook_token'] = get_cached_settings_dict().get('whatsapp_meta_webhook_token', '')
    settings_map = settings_dict
    active_tab = request.GET.get('tab', 'profile')
    if active_tab == 'banks':
        active_tab = 'bank'

    if request.method == 'POST':
        action = request.POST.get('action', 'save_profile')
        active_tab = request.POST.get('active_tab', active_tab)
        if active_tab == 'banks':
            active_tab = 'bank'

        # -------------------------------------------------------------
        # TAB 6 ACTIONS: ROLES & USER MANAGEMENT (Class Owner & Dev Only)
        # -------------------------------------------------------------
        if action in ('save_roles_permissions', 'create_user', 'update_user', 'reset_user_password', 'delete_user'):
            if not is_admin:
                err_msg = "Access Denied: Only Class Owner or Developer can manage roles and permissions."
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': False, 'error': err_msg}, status=403)
                messages.error(request, err_msg)
                return redirect('/settings/?tab=profile')

            # 1. Save Granular Permissions for Branch Managers
            if action == 'save_roles_permissions':
                perm_fields = {
                    'can_view_students': request.POST.get('can_view_students') in ('true', '1', 'on'),
                    'can_add_students': request.POST.get('can_add_students') in ('true', '1', 'on'),
                    'can_edit_students': request.POST.get('can_edit_students') in ('true', '1', 'on'),
                    'can_delete_students': request.POST.get('can_delete_students') in ('true', '1', 'on'),
                    'can_promote_students': request.POST.get('can_promote_students') in ('true', '1', 'on'),
                    'can_collect_fees': request.POST.get('can_collect_fees') in ('true', '1', 'on'),
                    'can_void_receipts': request.POST.get('can_void_receipts') in ('true', '1', 'on'),
                    'can_view_dues': request.POST.get('can_view_dues') in ('true', '1', 'on'),
                    'can_send_fee_reminders': request.POST.get('can_send_fee_reminders') in ('true', '1', 'on'),
                    'can_view_expenses': request.POST.get('can_view_expenses') in ('true', '1', 'on'),
                    'can_add_expenses': request.POST.get('can_add_expenses') in ('true', '1', 'on'),
                    'can_delete_expenses': request.POST.get('can_delete_expenses') in ('true', '1', 'on'),
                    'can_view_reports': request.POST.get('can_view_reports') in ('true', '1', 'on'),
                    'can_view_daily_reports': request.POST.get('can_view_daily_reports') in ('true', '1', 'on'),
                    'can_export_reports': request.POST.get('can_export_reports') in ('true', '1', 'on'),
                    'can_manage_courses': request.POST.get('can_manage_courses') in ('true', '1', 'on'),
                    'can_manage_sessions': request.POST.get('can_manage_sessions') in ('true', '1', 'on'),
                    'restricted_to_assigned_branch': request.POST.get('restricted_to_assigned_branch') in ('true', '1', 'on'),
                    'can_access_backup': request.POST.get('can_access_backup') in ('true', '1', 'on'),
                    'can_access_settings': request.POST.get('can_access_settings') in ('true', '1', 'on'),
                }
                RolePermission.objects.update_or_create(
                    role='BRANCH_MANAGER',
                    user__isnull=True,
                    defaults=perm_fields
                )
                invalidate_permissions_cache()
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'message': 'Branch Manager permissions updated successfully!'})
                messages.success(request, "Branch Manager permissions updated successfully!")
                return redirect('/settings/?tab=roles')

            # 2. Create User (Branch Manager or Class Owner)
            elif action == 'create_user':
                new_name = request.POST.get('name', '').strip()
                new_username = request.POST.get('username', '').strip().lower()
                new_password = request.POST.get('password', '').strip()
                new_role = request.POST.get('role', 'BRANCH_MANAGER').strip()
                new_branch_id = request.POST.get('branch_id', '').strip() or None
                new_is_active = request.POST.get('is_active') in ('true', '1', 'on') if 'is_active' in request.POST else True

                if new_role not in ('BRANCH_MANAGER', 'CLASS_OWNER'):
                    err_msg = "Invalid role selected. Accounts must be Branch Manager or Class Owner."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=403)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                if not new_name or not new_username or not new_password:
                    err_msg = "Please provide Name, Username, and Password for the new user."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                if len(new_password) < 6:
                    err_msg = "Initial Password must be at least 6 characters long."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                if new_role == 'BRANCH_MANAGER' and not new_branch_id:
                    err_msg = "Please select an assigned operational branch for the Branch Manager."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                if User.objects.filter(username=new_username).exists():
                    err_msg = f"Username '@{new_username}' is already in use. Please pick another username."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                assigned_branch = None
                if new_role == 'BRANCH_MANAGER' and new_branch_id:
                    assigned_branch = Branch.objects.filter(id=new_branch_id, is_active=True).first()

                pw_hash, pw_salt = hash_password(new_password)
                new_user = User.objects.create(
                    name=new_name,
                    username=new_username,
                    password=pw_hash,
                    salt=pw_salt,
                    role=new_role,
                    branch=assigned_branch,
                    is_active=new_is_active,
                )

                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'message': f"User account @{new_user.username} created successfully!"})
                messages.success(request, f"User account @{new_user.username} created successfully!")
                return redirect('/settings/?tab=roles')

            # 3. Update Existing User
            elif action == 'update_user':
                target_user_id = request.POST.get('user_id', '').strip()
                target_user = get_object_or_404(User, id=target_user_id)

                if target_user.is_developer and not (current_user and current_user.is_developer):
                    err_msg = "Only developers can modify a Developer account."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=403)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                new_role = request.POST.get('role', target_user.role).strip()
                if new_role not in ('BRANCH_MANAGER', 'CLASS_OWNER'):
                    err_msg = "Invalid role selected. Cannot assign Developer privileges via settings."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=403)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                # Protect against demoting the sole active Class Owner
                if target_user.is_class_owner and new_role != 'CLASS_OWNER':
                    if User.objects.filter(role='CLASS_OWNER', is_active=True).count() <= 1:
                        err_msg = "Cannot change role: At least one active Class Owner is required to administer the institute."
                        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                            return JsonResponse({'success': False, 'error': err_msg}, status=400)
                        messages.error(request, err_msg)
                        return redirect('/settings/?tab=roles')

                desired_active = request.POST.get('is_active') in ('true', '1', 'on')
                # Protect current logged in user from self-deactivation
                if str(target_user.id) == str(current_user.id) and not desired_active:
                    err_msg = "You cannot deactivate your own logged-in user account."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                target_user.name = request.POST.get('name', target_user.name).strip()
                target_user.role = new_role
                target_user.is_active = desired_active

                if target_user.role == 'CLASS_OWNER' or target_user.is_developer:
                    target_user.branch = None
                else:
                    target_branch_id = request.POST.get('branch_id', '').strip()
                    if target_branch_id:
                        target_user.branch = Branch.objects.filter(id=target_branch_id).first()
                    else:
                        target_user.branch = None

                new_password = (request.POST.get('new_password') or request.POST.get('password') or '').strip()
                if new_password:
                    if len(new_password) < 6:
                        err_msg = "New password must be at least 6 characters long."
                        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                            return JsonResponse({'success': False, 'error': err_msg}, status=400)
                        messages.error(request, err_msg)
                        return redirect('/settings/?tab=roles')
                    pw_hash, pw_salt = hash_password(new_password)
                    target_user.password = pw_hash
                    target_user.salt = pw_salt

                target_user.save()
                invalidate_permissions_cache(target_user.id)

                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'message': f"User @{target_user.username} updated successfully!"})
                messages.success(request, f"User @{target_user.username} updated successfully!")
                return redirect('/settings/?tab=roles')

            # 4. Reset User Password
            elif action == 'reset_user_password':
                target_user_id = request.POST.get('user_id', '').strip()
                target_user = get_object_or_404(User, id=target_user_id)
                if target_user.is_developer and not (current_user and current_user.is_developer):
                    err_msg = "Only developers can reset a Developer account password."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=403)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')
                new_password = request.POST.get('new_password', '').strip()

                if not new_password or len(new_password) < 6:
                    err_msg = "Please enter a valid new password (minimum 6 characters)."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                pw_hash, pw_salt = hash_password(new_password)
                target_user.password = pw_hash
                target_user.salt = pw_salt
                target_user.save()

                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'message': f"Password for @{target_user.username} reset successfully!"})
                messages.success(request, f"Password for @{target_user.username} reset successfully!")
                return redirect('/settings/?tab=roles')

            # 5. Delete User Account
            elif action == 'delete_user':
                target_user_id = request.POST.get('user_id', '').strip()
                target_user = get_object_or_404(User, id=target_user_id)

                if str(target_user.id) == str(current_user.id):
                    err_msg = "You cannot delete your own logged-in user account."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                if target_user.is_developer:
                    err_msg = "Developer account cannot be deleted from the settings portal."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                # Protect sole active Class Owner
                if target_user.is_class_owner and User.objects.filter(role='CLASS_OWNER', is_active=True).count() <= 1:
                    err_msg = "Cannot delete the sole active Class Owner account. Please promote or designate another Class Owner first."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                        return JsonResponse({'success': False, 'error': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('/settings/?tab=roles')

                username_deleted = target_user.username
                target_user.delete()
                invalidate_permissions_cache(target_user_id)

                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json':
                    return JsonResponse({'success': True, 'message': f"User account @{username_deleted} has been deleted."})
                messages.success(request, f"User account @{username_deleted} has been deleted.")
                return redirect('/settings/?tab=roles')

        if action == 'upload_logo':
            if not request.FILES.get('logo'):
                messages.error(request, "Please select an image file to upload as the class logo.")
                return redirect(f"/settings/?tab={active_tab}")
            logo_file = request.FILES['logo']
            if logo_file.size > 5 * 1024 * 1024:
                messages.error(request, "Logo file size must not exceed 5 MB.")
                return redirect(f"/settings/?tab={active_tab}")
            try:
                save_master_logo(logo_file)
                messages.success(request, "Class / Institute logo uploaded successfully!")
            except Exception as e:
                messages.error(request, f"Failed to upload logo: {str(e)}")
            return redirect(f"/settings/?tab={active_tab}")

        elif action == 'remove_logo':
            try:
                remove_master_logo()
                messages.success(request, "Class / Institute logo removed.")
            except Exception as e:
                messages.error(request, f"Failed to remove logo: {str(e)}")
            return redirect(f"/settings/?tab={active_tab}")

        elif action == 'test_whatsapp' or request.POST.get('action_test_send'):
            test_recipient = request.POST.get('test_recipient', '').strip()
            if not test_recipient:
                messages.error(request, "Please enter a valid 10-digit mobile number for the test alert.")
                return redirect("/settings/?tab=whatsapp")

            # Persist any updated provider/mode/endpoint if submitted along with test (preserve blank secret tokens)
            for k in [
                'whatsapp_enabled', 'whatsapp_provider', 'whatsapp_mode', 'whatsapp_endpoint', 'whatsapp_sender_phone',
                'whatsapp_meta_phone_id', 'whatsapp_meta_waba_id', 'whatsapp_meta_access_token',
                'whatsapp_meta_app_id', 'whatsapp_meta_api_version', 'whatsapp_meta_webhook_token',
                'whatsapp_meta_template_receipt', 'whatsapp_meta_template_welcome',
                'whatsapp_meta_template_reminder', 'whatsapp_meta_template_lang',
            ]:
                if k in request.POST:
                    val = request.POST.get(k, '').strip()
                    if k in ('whatsapp_meta_access_token', 'whatsapp_meta_webhook_token') and not val:
                        continue
                    SystemSetting.objects.update_or_create(key=k, defaults={'value': val})
            invalidate_global_context_cache()
            settings_map = get_cached_settings_dict()

            user_id = request.session.get('user_id')
            user_obj = User.objects.filter(id=user_id).first() if user_id else None
            sender_name = getattr(user_obj, 'name', None) or (getattr(request, 'current_user', None) and getattr(request.current_user, 'name', None)) or 'Admin'
            now_str = timezone.localtime().strftime('%d-%b-%Y %I:%M %p')
            institute_label = settings_map.get('institute_name', 'Institute Management System')
            rate_label = settings_map.get('whatsapp_rate_per_message', '0.40')
            prov = request.POST.get('whatsapp_provider') or settings_map.get('whatsapp_provider', 'LOCAL_WHATSAPP')
            prov_label = "Official WhatsApp Cloud API (Meta Graph API)" if prov == 'META_OFFICIAL' else "Dedicated Automated WhatsApp Gateway"
            msg_text = (
                f"🌟 *TEST PING — {institute_label}* 🚀\n\n"
                f"Namaskar! Greetings from {institute_label}.\n"
                f"✅ Your WhatsApp Gateway is *ONLINE, CONNECTED & FUNCTIONAL*!\n\n"
                f"• Provider: {prov_label}\n"
                f"• Rate: ₹{rate_label} (40 Paise) per message\n"
                f"• Verified At: {now_str}\n\n"
                f"Student fee receipts, reminders, and admission alerts are now active."
            )
            res = dispatch_whatsapp_message(
                recipient=test_recipient,
                message=msg_text,
                message_type='SYSTEM_TEST',
                recipient_name='Test Recipient',
                entity_id='SYSTEM_TEST',
                sent_by=sender_name
            )
            if res.get('success'):
                messages.success(request, f"Test WhatsApp alert dispatched successfully to +{test_recipient}!")
            else:
                messages.error(request, f"Failed to dispatch test alert: {res.get('error')}")
            return redirect("/settings/?tab=whatsapp")

        else:
            # Handle checkboxes specifically when saving WhatsApp tab
            if active_tab == 'whatsapp' or action == 'save_whatsapp':
                whatsapp_checkboxes = ['whatsapp_enabled', 'whatsapp_receipt_auto', 'whatsapp_reminder_auto', 'whatsapp_admission_auto']
                for cb in whatsapp_checkboxes:
                    val = 'true' if request.POST.get(cb) in ('true', 'on', '1') else 'false'
                    SystemSetting.objects.update_or_create(key=cb, defaults={'value': val})

            # Save any other fields posted in the request
            all_fields = [
                'institute_name', 'tagline', 'phone', 'email',
                'address', 'address_line_2', 'city', 'taluka', 'district', 'state', 'pincode',
                'website', 'receipt_footer', 'receipt_prefix', 'receipt_signatory',
                'bank_beneficiary_name', 'bank_name', 'bank_account_no', 'bank_ifsc', 'bank_branch', 'upi_id',
                'whatsapp_provider', 'whatsapp_mode', 'whatsapp_endpoint', 'whatsapp_sender_phone',
                'whatsapp_meta_phone_id', 'whatsapp_meta_waba_id', 'whatsapp_meta_access_token',
                'whatsapp_meta_app_id', 'whatsapp_meta_api_version', 'whatsapp_meta_webhook_token',
                'whatsapp_meta_template_receipt', 'whatsapp_meta_template_welcome',
                'whatsapp_meta_template_reminder', 'whatsapp_meta_template_lang',
            ]
            for f in all_fields:
                if f in request.POST:
                    val = request.POST.get(f, '').strip()
                    if f in ('whatsapp_meta_access_token', 'whatsapp_meta_webhook_token') and not val:
                        continue
                    SystemSetting.objects.update_or_create(
                        key=f,
                        defaults={'value': val}
                    )

            # Optional logo upload bundled with the form
            if request.FILES.get('logo'):
                logo_file = request.FILES['logo']
                if logo_file.size > 5 * 1024 * 1024:
                    messages.warning(request, "Settings saved, but uploaded logo exceeds 5 MB limit.")
                else:
                    try:
                        save_master_logo(logo_file)
                    except Exception as e:
                        messages.warning(request, f"Settings saved, but logo upload failed: {str(e)}")

            invalidate_global_context_cache()
            messages.success(request, "Settings updated successfully!")
            return redirect(f"/settings/?tab={active_tab}")

    settings_dict = get_institute_settings_dict(include_secrets=False)
    settings_dict['whatsapp_meta_webhook_token'] = get_cached_settings_dict().get('whatsapp_meta_webhook_token', '')

    if request.GET.get('format') == 'json' or request.headers.get('Accept') == 'application/json':
        return JsonResponse(get_institute_settings_dict(include_secrets=False))

    receipt_counters = ReceiptCounter.objects.select_related('branch', 'session').order_by('branch__name', '-session__start_date')[:25]
    health_logs = HealthLog.objects.order_by('-created_at')[:30]

    # Notification Logs & Metric Statistics (Tabs 4 & 5)
    notif_qs = NotificationLog.objects.all().order_by('-created_at')
    total_notifications = notif_qs.count()
    sent_notifications = notif_qs.filter(status='SENT').count()
    simulated_notifications = notif_qs.filter(status='SIMULATED').count()
    failed_notifications = notif_qs.filter(status='FAILED').count()

    search_q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    type_filter = request.GET.get('type', '').strip()

    filtered_logs = notif_qs
    if search_q:
        filtered_logs = filtered_logs.filter(
            Q(recipient_mobile__icontains=search_q) |
            Q(recipient_name__icontains=search_q) |
            Q(entity_id__icontains=search_q) |
            Q(message_text__icontains=search_q)
        )
    if status_filter:
        filtered_logs = filtered_logs.filter(status=status_filter)
    if type_filter:
        filtered_logs = filtered_logs.filter(message_type=type_filter)

    recent_dispatches = notif_qs[:5]
    audit_logs = filtered_logs[:100]

    # Roles & Users Management Data (Tab 6)
    all_users = User.objects.select_related('branch')
    users_list = all_users.exclude(role='DEVELOPER').order_by('role', 'name')
    bm_permissions, _ = RolePermission.objects.get_or_create(
        role='BRANCH_MANAGER',
        user__isnull=True,
        defaults=DEFAULT_BRANCH_MANAGER_PERMISSIONS,
    )
    active_branches = list(Branch.objects.filter(is_active=True).order_by('name'))

    total_users_count = users_list.count()
    class_owners_count = all_users.filter(role='CLASS_OWNER').count()
    branch_managers_count = all_users.filter(role='BRANCH_MANAGER').count()
    developers_count = all_users.filter(role='DEVELOPER').count()
    today_display = timezone.localtime().strftime('%A, %d %B %Y')

    master_logo_ctx = resolve_master_logo_context(settings_dict.get('logo_url', ''))
    context = {
        'settings': settings_dict,
        'settings_logo_preview_url': master_logo_ctx['software_logo_url'] if master_logo_ctx['exists_on_disk'] else '',
        'settings_logo_exists': master_logo_ctx['exists_on_disk'],
        'settings_logo_missing': master_logo_ctx['is_missing'],
        'receipt_counters': receipt_counters,
        'health_logs': health_logs,
        'total_notifications': total_notifications,
        'sent_notifications': sent_notifications,
        'simulated_notifications': simulated_notifications,
        'failed_notifications': failed_notifications,
        'recent_dispatches': recent_dispatches,
        'audit_logs': audit_logs,
        'search_query': search_q,
        'current_status': status_filter,
        'current_type': type_filter,
        'today_display': today_display,
        'active_tab': active_tab,
        'users_list': users_list,
        'bm_permissions': bm_permissions,
        'active_branches': active_branches,
        'total_users_count': total_users_count,
        'class_owners_count': class_owners_count,
        'branch_managers_count': branch_managers_count,
        'developers_count': developers_count,
    }
    return render(request, 'settings.html', context)


# -----------------------------------------------------------------------------
# Settings REST API Endpoints (100% React Parity)
# -----------------------------------------------------------------------------

ALLOWED_API_SETTINGS_KEYS = {
    'institute_name', 'tagline', 'phone', 'email',
    'address', 'address_line_2', 'city', 'taluka', 'district', 'state', 'pincode',
    'website', 'receipt_footer', 'receipt_prefix', 'receipt_signatory',
    'bank_beneficiary_name', 'bank_name', 'bank_account_no', 'bank_ifsc', 'bank_branch', 'upi_id',
    'whatsapp_enabled', 'whatsapp_provider', 'whatsapp_mode', 'whatsapp_endpoint', 'whatsapp_sender_phone',
    'whatsapp_receipt_auto', 'whatsapp_reminder_auto', 'whatsapp_admission_auto',
    'whatsapp_meta_phone_id', 'whatsapp_meta_waba_id', 'whatsapp_meta_access_token',
    'whatsapp_meta_app_id', 'whatsapp_meta_api_version', 'whatsapp_meta_webhook_token',
    'whatsapp_meta_template_receipt', 'whatsapp_meta_template_welcome',
    'whatsapp_meta_template_reminder', 'whatsapp_meta_template_lang',
}


def api_settings_view(request):
    """GET /api/settings/ or POST /api/settings/ matching React backend."""
    if not can_manage_system(request):
        return JsonResponse({'error': 'You do not have permission to access or modify system settings.'}, status=403)

    if request.method == 'GET':
        return JsonResponse(get_institute_settings_dict(include_secrets=False))

    elif request.method == 'POST':
        try:
            body = {}
            if request.body:
                try:
                    body = json.loads(request.body.decode('utf-8'))
                except Exception:
                    pass
            data = body or request.POST
            for key, val in data.items():
                if key not in ALLOWED_API_SETTINGS_KEYS:
                    continue
                if val is not None:
                    val_str = str(val).strip()
                    if key in ('whatsapp_meta_access_token', 'whatsapp_meta_webhook_token') and not val_str:
                        continue
                    SystemSetting.objects.update_or_create(
                        key=key,
                        defaults={'value': val_str}
                    )
            invalidate_global_context_cache()
            return JsonResponse({'success': True, 'message': 'Settings saved successfully'})
        except Exception as e:
            return JsonResponse({'error': 'Failed to save settings', 'details': str(e)}, status=500)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


def api_settings_logo_view(request):
    """POST /api/settings/logo/ or DELETE /api/settings/logo/ matching React backend."""
    if request.method == 'POST':
        if not can_manage_system(request):
            return JsonResponse({'error': 'You do not have permission to modify the institute logo.'}, status=403)
        logo_file = request.FILES.get('logo')
        if not logo_file:
            return JsonResponse({'error': 'No logo image file was provided'}, status=400)
        if logo_file.size > 5 * 1024 * 1024:
            return JsonResponse({'error': 'Logo file size must not exceed 5 MB'}, status=400)
        try:
            logo_url = save_master_logo(logo_file)
            logo_ctx = resolve_master_logo_context(logo_url)
            return JsonResponse({
                'success': True,
                'logoUrl': logo_url,
                'previewUrl': logo_ctx['software_logo_url'],
                'message': 'Class / Institute logo updated successfully',
            })
        except ValueError as ve:
            return JsonResponse({'error': str(ve)}, status=400)
        except Exception as e:
            return JsonResponse({'error': 'Failed to upload logo', 'details': str(e)}, status=500)

    elif request.method in ('DELETE', 'POST') and (request.method == 'DELETE' or request.POST.get('action') == 'delete'):
        if not can_manage_system(request):
            return JsonResponse({'error': 'You do not have permission to modify the institute logo.'}, status=403)
        try:
            remove_master_logo()
            return JsonResponse({'success': True, 'message': 'Class / Institute logo removed'})
        except Exception as e:
            return JsonResponse({'error': 'Failed to delete logo', 'details': str(e)}, status=500)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


def _serve_logo_asset_file(disk_path, fallback_filename='logo-master.png'):
    """Serves a validated logo file directly from disk with safe static fallback."""
    target_path = disk_path if (disk_path and os.path.isfile(disk_path)) else os.path.join(
        str(settings.BASE_DIR), 'apps', 'MyApp', 'static', 'images', fallback_filename
    )
    if not os.path.isfile(target_path):
        target_path = os.path.join(str(settings.BASE_DIR), 'apps', 'MyApp', 'static', 'images', 'favicon.png')
    if not os.path.isfile(target_path):
        return HttpResponse(status=404)
    with open(target_path, 'rb') as fp:
        payload = fp.read()
    resp = HttpResponse(payload, content_type=get_logo_mime_type(target_path))
    resp['Cache-Control'] = 'public, max-age=86400'
    resp['X-Content-Type-Options'] = 'nosniff'
    return resp


@require_GET
def institute_logo_asset_view(request):
    """Serves the uploaded central Settings logo from MEDIA_ROOT (with static fallback)."""
    kind = (request.GET.get('kind') or '').strip().lower()
    fallback_name = 'favicon.png' if kind == 'favicon' else 'logo-master.png'
    try:
        raw_logo_url = get_cached_settings_dict().get('logo_url', '')
        disk_path = resolve_media_disk_path(raw_logo_url)
    except Exception:
        disk_path = None
    return _serve_logo_asset_file(disk_path, fallback_filename=fallback_name)


@require_GET
def branch_logo_asset_view(request, branch_id):
    """Serves a dedicated Branch billing logo from MEDIA_ROOT, falling back to master logo."""
    disk_path = None
    try:
        branch = Branch.objects.filter(id=branch_id).first()
        if branch and branch.logo_url:
            disk_path = resolve_media_disk_path(branch.logo_url)
    except Exception:
        disk_path = None
    if disk_path:
        return _serve_logo_asset_file(disk_path, fallback_filename='logo-master.png')
    return institute_logo_asset_view(request)


def _get_whatsapp_bridge_connection(settings_map=None):
    """
    Returns (base_urls, headers) for querying the local/configured WhatsApp bridge.
    Prefers 127.0.0.1 over localhost so dual-stack/Windows systems never stall
    on IPv6 [::1] connection refusals against an IPv4-bound bridge.
    """
    from urllib.parse import urlparse

    if settings_map is None:
        settings_map = get_cached_settings_dict()

    configured_ep = (settings_map.get('whatsapp_endpoint') or '').strip()
    bridge_token = (os.getenv('WHATSAPP_BRIDGE_TOKEN') or settings_map.get('whatsapp_bridge_token') or '').strip()
    headers = {'Accept': 'application/json'}
    if bridge_token:
        headers['X-Bridge-Token'] = bridge_token

    bases = []

    def _add_base(url_str):
        if url_str and url_str not in bases:
            bases.append(url_str)

    if configured_ep:
        try:
            parsed = urlparse(configured_ep)
            if parsed.scheme in ('http', 'https') and parsed.netloc:
                if (parsed.hostname or '').lower() == 'localhost':
                    port_part = f":{parsed.port}" if parsed.port else ""
                    _add_base(f"{parsed.scheme}://127.0.0.1{port_part}")
                _add_base(f"{parsed.scheme}://{parsed.netloc}")
        except Exception:
            pass

    for fallback in ('http://127.0.0.1:3000', 'http://localhost:3000'):
        _add_base(fallback)

    return bases, headers


def api_whatsapp_status_view(request):
    """
    GET /api/settings/whatsapp-status/
    High-performance internal proxy for checking local WhatsApp bridge status (Port 3000).
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    if not (has_permission(current_user, 'can_access_settings') or has_permission(current_user, 'can_send_fee_reminders') or can_manage_system(request)):
        return JsonResponse({'success': False, 'error': 'Access Denied'}, status=403)

    import urllib.request
    import json

    endpoints, bridge_headers = _get_whatsapp_bridge_connection()

    for base in endpoints:
        try:
            req = urllib.request.Request(f"{base}/health", headers=bridge_headers)
            with urllib.request.urlopen(req, timeout=1.8) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode('utf-8'))
                    # If health didn't include qrDataUrl yet and status is QR_READY, grab it from /qr
                    if data.get('status') == 'QR_READY' and not data.get('qrDataUrl'):
                        try:
                            qr_req = urllib.request.Request(f"{base}/qr?json=true", headers=bridge_headers)
                            with urllib.request.urlopen(qr_req, timeout=1.5) as qr_resp:
                                if qr_resp.status == 200:
                                    qr_data = json.loads(qr_resp.read().decode('utf-8'))
                                    data['qrDataUrl'] = qr_data.get('qrDataUrl')
                        except Exception:
                            pass
                    data['endpoint'] = f"{base}/send"
                    data['serverProxy'] = True
                    response = JsonResponse(data)
                    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
                    return response
        except Exception:
            continue

    response = JsonResponse({
        'success': False,
        'status': 'OFFLINE',
        'isReady': False,
        'error': 'Local WhatsApp Bridge is not running on port 3000.',
        'endpoint': 'http://localhost:3000/send'
    })
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


def api_whatsapp_qr_view(request):
    """
    GET /api/settings/whatsapp-qr/
    Proxies live WhatsApp QR code directly from the local bridge (Port 3000).
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    if not (has_permission(current_user, 'can_access_settings') or can_manage_system(request)):
        return JsonResponse({'success': False, 'error': 'Access Denied'}, status=403)

    import urllib.request
    import urllib.error
    import json
    import base64
    from django.http import HttpResponse

    is_img = request.GET.get('format', '').lower() == 'img'
    is_json = request.GET.get('json', '').lower() in ('true', '1')
    target = '/qr?json=true' if (is_json or is_img) else '/qr'
    endpoints, base_headers = _get_whatsapp_bridge_connection()

    for base in endpoints:
        try:
            qr_headers = dict(base_headers)
            qr_headers['Accept'] = 'application/json' if (is_json or is_img) else 'text/html,application/xhtml+xml,application/xml'
            req = urllib.request.Request(
                f"{base}{target}",
                headers=qr_headers
            )
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                content = resp.read()
                if is_img:
                    data = json.loads(content.decode('utf-8'))
                    qr_data_url = data.get('qrDataUrl') or ''
                    if 'base64,' in qr_data_url:
                        b64_str = qr_data_url.split('base64,')[1]
                        img_bytes = base64.b64decode(b64_str)
                        http_resp = HttpResponse(img_bytes, content_type='image/png')
                        http_resp['Cache-Control'] = 'no-cache, no-store, must-revalidate'
                        return http_resp
                    return HttpResponse(b'', status=204)

                if is_json:
                    resp_json = JsonResponse(json.loads(content.decode('utf-8')))
                    resp_json['Cache-Control'] = 'no-cache, no-store, must-revalidate'
                    return resp_json

                http_resp = HttpResponse(content, content_type='text/html; charset=utf-8')
                http_resp['Cache-Control'] = 'no-cache, no-store, must-revalidate'
                return http_resp
        except urllib.error.HTTPError as http_err:
            try:
                body = http_err.read()
                if is_json:
                    return JsonResponse(json.loads(body.decode('utf-8')), status=http_err.code)
                if is_img:
                    return HttpResponse(b'', status=204)
                return HttpResponse(body, content_type='text/html; charset=utf-8', status=http_err.code)
            except Exception:
                pass
        except Exception:
            continue

    if is_img:
        return HttpResponse(b'', status=503)
    if is_json:
        return JsonResponse({'success': False, 'error': 'Bridge is offline on port 3000'}, status=503)
    return HttpResponse(
        '<div style="font-family:sans-serif;padding:32px;text-align:center;">'
        '<h3>WhatsApp Bridge Offline</h3>'
        '<p>Please start the WhatsApp service using <code>sudo systemctl restart sutawane-whatsapp</code> or double-click <code>start_whatsapp_bridge.bat</code>.</p>'
        '</div>',
        status=503,
        content_type='text/html; charset=utf-8'
    )


def api_whatsapp_action_view(request):
    """
    POST /api/settings/whatsapp-action/
    Proxies administrative actions (unlink/logout/reset, restart) to local WhatsApp bridge (Port 3000).
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'error': 'Authentication required'}, status=401)
    if not (has_permission(current_user, 'can_access_settings') or can_manage_system(request)):
        return JsonResponse({'error': 'Access Denied'}, status=403)

    import urllib.request
    import json

    action = (request.POST.get('action') or request.GET.get('action') or '').strip().lower()
    if not action and (request.content_type or '').startswith('application/json'):
        try:
            body_json = json.loads(request.body.decode('utf-8'))
            action = str((body_json or {}).get('action') or '').strip().lower()
        except Exception:
            action = ''
    action = action or 'logout'

    target_path = '/logout' if action in ('unlink', 'logout', 'reset') else '/restart'
    endpoints, base_headers = _get_whatsapp_bridge_connection()
    act_headers = dict(base_headers)
    act_headers['Content-Type'] = 'application/json'

    for base in endpoints:
        try:
            req = urllib.request.Request(
                f"{base}{target_path}",
                data=b'{}',
                headers=act_headers,
                method='POST'
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                return JsonResponse(data)
        except Exception:
            continue

    return JsonResponse({
        'success': False,
        'error': 'Could not reach local WhatsApp bridge on port 3000.'
    }, status=503)


@require_POST
def api_verify_meta_credentials_view(request):
    """
    POST /api/settings/meta-verify/
    Verifies Meta Official WhatsApp Cloud API credentials by pinging Graph API.
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    if not (has_permission(current_user, 'can_access_settings') or can_manage_system(request)):
        return JsonResponse({'success': False, 'error': 'Access Denied'}, status=403)

    import urllib.request
    import urllib.error
    import json

    settings_map = get_cached_settings_dict()
    phone_id = (request.POST.get('phone_id') or settings_map.get('whatsapp_meta_phone_id', '')).strip()
    access_token = (request.POST.get('access_token') or settings_map.get('whatsapp_meta_access_token', '')).strip()
    api_version = (request.POST.get('api_version') or settings_map.get('whatsapp_meta_api_version', 'v21.0')).strip() or 'v21.0'

    if not phone_id or not access_token:
        return JsonResponse({
            'success': False,
            'status': 'MISSING_CREDENTIALS',
            'error': 'Both Phone Number ID and Permanent Access Token are required to test Meta Cloud API.'
        }, status=400)

    if not re.fullmatch(r'v\d+\.\d+', api_version):
        return JsonResponse({
            'success': False,
            'status': 'INVALID_INPUT',
            'error': 'Invalid Meta Graph API version format (expected e.g. v21.0).'
        }, status=400)
    if not re.fullmatch(r'[0-9A-Za-z_-]{1,64}', phone_id):
        return JsonResponse({
            'success': False,
            'status': 'INVALID_INPUT',
            'error': 'Invalid Meta Phone Number ID format.'
        }, status=400)

    url = f"https://graph.facebook.com/{api_version}/{phone_id}?fields=display_phone_number,verified_name,code_verification_status,quality_rating,id"
    req = urllib.request.Request(
        url,
        headers={
            'Authorization': f'Bearer {access_token}',
            'Accept': 'application/json'
        }
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            return JsonResponse({
                'success': True,
                'status': 'VERIFIED',
                'phone_number': data.get('display_phone_number'),
                'verified_name': data.get('verified_name'),
                'code_verification_status': data.get('code_verification_status'),
                'quality_rating': data.get('quality_rating'),
                'phone_id': data.get('id'),
            })
    except urllib.error.HTTPError as e:
        err_body = e.read().decode('utf-8') if e.fp else str(e)
        try:
            err_json = json.loads(err_body)
            err_msg = err_json.get('error', {}).get('message', err_body)
        except Exception:
            err_msg = err_body
        return JsonResponse({
            'success': False,
            'status': 'ERROR',
            'error': f"Meta Graph API error (HTTP {e.code}): {err_msg}"
        }, status=200)
    except Exception as ex:
        return JsonResponse({
            'success': False,
            'status': 'CONNECTION_ERROR',
            'error': f"Network error connecting to Meta Graph API: {str(ex)}"
        }, status=200)


from django.views.decorators.csrf import csrf_exempt

@csrf_exempt
def api_whatsapp_meta_webhook_view(request):
    """
    Official Meta WhatsApp Cloud API Webhook Handler.
    GET: Handles Meta Webhook verification challenge (requires configured verify token).
    POST: Validates webhook configuration and optional X-Hub-Signature-256 before updating delivery receipts.
    """
    settings_map = get_cached_settings_dict()
    configured_token = (settings_map.get('whatsapp_meta_webhook_token') or '').strip()
    app_secret = (settings_map.get('whatsapp_meta_app_secret') or os.getenv('WHATSAPP_META_APP_SECRET') or '').strip()

    if request.method == 'GET':
        mode = request.GET.get('hub.mode')
        verify_token = (request.GET.get('hub.verify_token') or '').strip()
        challenge = request.GET.get('hub.challenge')

        if mode == 'subscribe':
            if not configured_token or not hmac.compare_digest(verify_token, configured_token):
                return HttpResponse('Verification token mismatch', content_type='text/plain', status=403)
            return HttpResponse(challenge or 'CHALLENGE_ACCEPTED', content_type='text/plain', status=200)
        return HttpResponse('Invalid webhook challenge mode', content_type='text/plain', status=400)

    elif request.method == 'POST':
        if not configured_token:
            return HttpResponse('Webhook is not configured', content_type='text/plain', status=403)

        if app_secret:
            sig_header = (request.headers.get('X-Hub-Signature-256') or '').strip()
            expected_sig = 'sha256=' + hmac.new(
                app_secret.encode('utf-8'),
                request.body or b'',
                hashlib.sha256,
            ).hexdigest()
            if not sig_header or not hmac.compare_digest(sig_header, expected_sig):
                return HttpResponse('Invalid webhook signature', content_type='text/plain', status=403)

        try:
            body = json.loads(request.body.decode('utf-8'))
            entries = body.get('entry', [])
            for entry in entries:
                for change in entry.get('changes', []):
                    value = change.get('value', {})
                    statuses = value.get('statuses', [])
                    for s in statuses:
                        status = s.get('status')
                        recipient_id = str(s.get('recipient_id', '') or '')
                        if status == 'failed' and recipient_id:
                            errors = s.get('errors', [])
                            err_msg = errors[0].get('message') if errors else 'Delivery failed'
                            latest_id = (
                                NotificationLog.objects.filter(recipient_mobile__endswith=recipient_id[-10:])
                                .order_by('-created_at')
                                .values_list('id', flat=True)
                                .first()
                            )
                            if latest_id:
                                NotificationLog.objects.filter(id=latest_id).update(
                                    status='FAILED',
                                    response_payload=f"Meta Webhook: {err_msg}"[:2000],
                                )
            return HttpResponse('EVENT_RECEIVED', content_type='text/plain', status=200)
        except Exception:
            return HttpResponse('EVENT_RECEIVED', content_type='text/plain', status=200)

    return HttpResponse('Method not allowed', status=405)


def api_notification_logs_view(request):
    """
    GET /api/settings/notification-logs/
    High-performance real-time JSON API endpoint returning live notification KPI counts
    and paginated audit logs list.
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    if not (has_permission(current_user, 'can_access_settings') or has_permission(current_user, 'can_send_fee_reminders') or can_manage_system(request)):
        return JsonResponse({'success': False, 'error': 'Access Denied'}, status=403)
    notif_qs = NotificationLog.objects.all().order_by('-created_at')
    total_count = notif_qs.count()
    sent_count = notif_qs.filter(status='SENT').count()
    simulated_count = notif_qs.filter(status='SIMULATED').count()
    failed_count = notif_qs.filter(status='FAILED').count()

    search_q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    type_filter = request.GET.get('type', '').strip()

    limit = _parse_safe_int(request.GET.get('limit', 100), default=100, min_val=1, max_val=300)

    filtered_logs = notif_qs
    if search_q:
        filtered_logs = filtered_logs.filter(
            Q(recipient_mobile__icontains=search_q) |
            Q(recipient_name__icontains=search_q) |
            Q(entity_id__icontains=search_q) |
            Q(message_text__icontains=search_q)
        )
    if status_filter:
        filtered_logs = filtered_logs.filter(status=status_filter)
    if type_filter:
        filtered_logs = filtered_logs.filter(message_type=type_filter)

    logs_list = []
    for idx, log in enumerate(filtered_logs[:limit], 1):
        logs_list.append({
            'id': str(log.id),
            'counter': idx,
            'recipientMobile': log.recipient_mobile,
            'recipientName': log.recipient_name or 'Parent',
            'category': log.get_message_type_display(),
            'categoryCode': log.message_type,
            'entityId': log.entity_id or '-',
            'provider': log.provider or 'LOCAL_WHATSAPP',
            'status': log.status,
            'dispatchedAt': timezone.localtime(log.created_at).strftime('%d %b %Y, %H:%M'),
            'timestamp': log.created_at.isoformat(),
            'sentBy': log.sent_by or 'System',
            'messageText': log.message_text or '',
            'messageSnippet': (log.message_text[:75] + '...') if len(log.message_text or '') > 75 else (log.message_text or ''),
            'responsePayload': log.response_payload or '',
        })

    from .context_processors import get_cached_settings_dict
    settings_map = get_cached_settings_dict()

    return JsonResponse({
        'success': True,
        'kpi': {
            'total': total_count,
            'sent': sent_count,
            'simulated': simulated_count,
            'failed': failed_count,
            'credits_balance': settings_map.get('whatsapp_credits_balance', 500),
            'messages_sent': settings_map.get('whatsapp_messages_sent_count', 0),
        },
        'count': len(logs_list),
        'total_filtered': filtered_logs.count(),
        'logs': logs_list,
        'timestamp': timezone.now().isoformat()
    })


def api_resend_notification_view(request):
    """
    POST /api/settings/resend-notification/
    Re-dispatches a previously failed or recorded notification log via dispatch_whatsapp_message.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    if not (has_permission(current_user, 'can_send_fee_reminders') or has_permission(current_user, 'can_access_settings') or can_manage_system(request)):
        return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to resend notifications.'}, status=403)

    log_id = request.POST.get('log_id') or request.GET.get('log_id')
    if not log_id:
        try:
            body = json.loads(request.body.decode('utf-8')) if request.body else {}
            log_id = body.get('log_id')
        except Exception:
            pass

    if not log_id:
        return JsonResponse({'success': False, 'error': 'Notification log ID is required.'}, status=400)

    try:
        log = NotificationLog.objects.get(id=log_id)
    except NotificationLog.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Log record not found.'}, status=404)

    sent_by_user = 'Admin (Retry)'
    if current_user and getattr(current_user, 'name', None):
        sent_by_user = f"{current_user.name} (Retry)"
    elif request.user and request.user.is_authenticated:
        sent_by_user = f"{request.user.username} (Retry)"

    result = dispatch_whatsapp_message(
        recipient=log.recipient_mobile,
        message=log.message_text,
        message_type=log.message_type,
        recipient_name=log.recipient_name,
        entity_id=log.entity_id or '',
        sent_by=sent_by_user
    )

    return JsonResponse({
        'success': result.get('success', False),
        'status': result.get('status'),
        'error': result.get('error'),
        'new_log_id': result.get('log_id'),
        'message': 'Notification re-dispatched successfully!' if result.get('success') else (result.get('error') or 'Re-dispatch failed.')
    })


def support_view(request):
    """
    Developer & Technical Support View.
    Displays direct contact details, quick WhatsApp chat, direct dial, email,
    and company website link for Rameshwar Pawar / Ultoxy Technologies.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not current_user:
        return redirect('login')

    context = {
        'page_title': 'Help & Support',
        'active_menu': 'support',
        'developer_name': 'Rameshwar Pawar',
        'developer_phone': '7776824564',
        'developer_phone_formatted': '+91 77768 24564',
        'company_name': 'Ultoxy Technologies',
        'company_website': 'https://ultoxy-tech.github.io/ultoxy/',
        'developer_email': 'ultoxy.tech@gmail.com',
    }
    return render(request, 'support.html', context)


# =====================================================================
# Website Inquiries & Lead Management Views
# =====================================================================

@require_POST
def api_public_inquiry_view(request):
    """
    Public Admission / Counseling Lead Submission API.
    Rate-limited per IP, protected by cryptographic CAPTCHA + honeypot,
    and length-validated to prevent spam flooding and DB errors.
    """
    if not _client_ip_rate_limit(request, 'public_inquiry', limit=15, window_seconds=600):
        return JsonResponse({
            'success': False,
            'error': 'Too many inquiry submissions from this network. Please try again in a few minutes.'
        }, status=429)

    try:
        if (request.content_type or '').startswith('application/json'):
            payload = json.loads(request.body.decode('utf-8'))
            if not isinstance(payload, dict):
                payload = {}
        else:
            payload = request.POST.dict()

        captcha_token = str(payload.get('captcha_token') or '').strip()
        captcha_answer = str(payload.get('captcha_answer') or '').strip()
        honeypot_val = str(payload.get('website_hp') or '').strip()

        captcha_ok, captcha_err = verify_captcha_submission(
            captcha_token,
            captcha_answer,
            expected_scope='public_inquiry',
            honeypot_value=honeypot_val,
        )
        if not captcha_ok:
            return JsonResponse({
                'success': False,
                'error': captcha_err,
                'captcha_error': True,
                'captcha': generate_captcha_challenge('public_inquiry'),
            }, status=400)

        student_name = (payload.get('student_name') or payload.get('name') or '').strip()[:120]
        phone = (payload.get('phone') or payload.get('mobile') or '').strip()[:25]
        standard_course = (payload.get('standard_course') or payload.get('standard') or 'General Inquiry').strip()[:100]
        preferred_branch = (payload.get('preferred_branch') or payload.get('campus') or payload.get('branch') or 'Vaijapur (Main Campus)').strip()[:100]
        message = (payload.get('message') or payload.get('notes') or '').strip()[:1000]
        parent_name = (payload.get('parent_name') or '').strip()[:120]
        email = (payload.get('email') or '').strip()[:150]

        if not student_name or not phone:
            return JsonResponse({
                'success': False,
                'error': 'Student Name and Phone Number are required.',
                'captcha': generate_captcha_challenge('public_inquiry'),
            }, status=400)

        # Generate unique inquiry number safely across concurrent workers: INQ-YYYY-XXXX
        current_year = timezone.localtime().year
        prefix = f"INQ-{current_year}-"
        inquiry = None
        for attempt in range(5):
            try:
                with transaction.atomic():
                    last_inq = WebsiteInquiry.objects.filter(inquiry_number__startswith=prefix).order_by('-inquiry_number').first()
                    if last_inq and last_inq.inquiry_number:
                        try:
                            seq = int(last_inq.inquiry_number.split('-')[-1]) + 1 + attempt
                        except (ValueError, IndexError):
                            seq = WebsiteInquiry.objects.count() + 1 + attempt
                    else:
                        seq = WebsiteInquiry.objects.count() + 1 + attempt
                    inquiry_number = f"{prefix}{seq:04d}"

                    inquiry = WebsiteInquiry.objects.create(
                        inquiry_number=inquiry_number,
                        student_name=student_name,
                        parent_name=parent_name or None,
                        phone=phone,
                        email=email or None,
                        standard_course=standard_course,
                        preferred_branch=preferred_branch,
                        message=message or None,
                        status='NEW',
                    )
                    InquiryFollowUp.objects.create(
                        inquiry=inquiry,
                        contact_method='WHATSAPP',
                        notes=f"Initial inquiry registered from Website ({preferred_branch}). Query: {message[:120] if message else 'Standard Batch Inquiry'}",
                        status_after='NEW',
                    )
                break
            except IntegrityError:
                if attempt == 4:
                    raise

        return JsonResponse({
            'success': True,
            'message': 'Inquiry successfully registered!',
            'inquiry_id': inquiry.id,
            'inquiry_number': inquiry.inquiry_number,
            'captcha': generate_captcha_challenge('public_inquiry'),
        })
    except Exception as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=500)


def inquiries_list_view(request):
    """
    Internal Inquiries Management Dashboard (Self-Dependent Prospect Register).
    Provides lead pipeline tracking, status filters, search, statistics cards,
    follow-up history modal, quick WhatsApp, and phone calling.
    Completely isolated from software Student admission records.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not current_user:
        return redirect('login')

    # Filters
    status_filter = request.GET.get('status', 'ALL')
    branch_filter = request.GET.get('branch', 'ALL')
    search_query = request.GET.get('q', '').strip()

    qs = WebsiteInquiry.objects.all().prefetch_related('followups').order_by('-created_at')

    if status_filter and status_filter != 'ALL':
        qs = qs.filter(status=status_filter)

    if branch_filter and branch_filter != 'ALL':
        qs = qs.filter(preferred_branch__icontains=branch_filter)

    if search_query:
        qs = qs.filter(
            Q(student_name__icontains=search_query) |
            Q(parent_name__icontains=search_query) |
            Q(phone__icontains=search_query) |
            Q(inquiry_number__icontains=search_query) |
            Q(standard_course__icontains=search_query)
        )

    # KPI Statistics
    all_inquiries = WebsiteInquiry.objects.all()
    today = timezone.now().date()
    total_count = all_inquiries.count()
    new_count = all_inquiries.filter(status='NEW').count()
    followup_due_count = all_inquiries.filter(
        next_followup_date__lte=today,
        status__in=['NEW', 'CONTACTED', 'FOLLOW_UP', 'DEMO_SCHEDULED']
    ).count()
    converted_count = all_inquiries.filter(status='CONVERTED').count()

    paginator = Paginator(qs, 25)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    context = {
        'page_title': 'Website Inquiries & Leads',
        'active_menu': 'inquiries',
        'page_obj': page_obj,
        'inquiries': page_obj.object_list,
        'status_filter': status_filter,
        'branch_filter': branch_filter,
        'search_query': search_query,
        'today': today,
        'kpi': {
            'total': total_count,
            'new': new_count,
            'followup_due': followup_due_count,
            'converted': converted_count,
        },
        'status_choices': WebsiteInquiry.STATUS_CHOICES,
    }
    return render(request, 'inquiries.html', context)


@require_POST
def api_inquiry_followup_view(request, inquiry_id):
    """Record a new follow-up interaction on an inquiry."""
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not current_user:
        return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=401)

    inquiry = get_object_or_404(WebsiteInquiry, id=inquiry_id)

    try:
        if request.content_type == 'application/json':
            payload = json.loads(request.body.decode('utf-8'))
        else:
            payload = request.POST.dict()

        contact_method = payload.get('contact_method', 'PHONE_CALL')
        notes = (payload.get('notes') or '').strip()
        new_status = payload.get('status') or inquiry.status
        next_followup_raw = payload.get('next_followup_date')

        next_date = None
        if next_followup_raw:
            try:
                next_date = datetime.strptime(next_followup_raw.strip(), '%Y-%m-%d').date()
            except ValueError:
                pass

        if not notes:
            return JsonResponse({'success': False, 'error': 'Follow-up notes cannot be empty.'}, status=400)

        with transaction.atomic():
            followup = InquiryFollowUp.objects.create(
                inquiry=inquiry,
                contact_method=contact_method,
                notes=notes,
                status_after=new_status,
                next_followup_date=next_date,
                recorded_by_name=(current_user.name or current_user.username) if current_user else 'Staff',
            )
            inquiry.status = new_status
            if next_date is not None:
                inquiry.next_followup_date = next_date
            inquiry.save(update_fields=['status', 'next_followup_date', 'updated_at'])

        return JsonResponse({
            'success': True,
            'message': 'Follow-up recorded successfully!',
            'followup': {
                'id': followup.id,
                'contact_method': followup.get_contact_method_display(),
                'notes': followup.notes,
                'status_after': followup.status_after,
                'next_followup_date': followup.next_followup_date.strftime('%d-%m-%Y') if followup.next_followup_date else None,
                'recorded_by': current_user.name or current_user.username,
                'created_at': timezone.localtime(followup.created_at).strftime('%d-%m-%Y %I:%M %p'),
            },
            'inquiry_status': inquiry.status,
            'inquiry_status_display': inquiry.get_status_display(),
        })
    except Exception as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=500)


@require_POST
def api_inquiry_status_view(request, inquiry_id):
    """Quick update of inquiry status."""
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=401)
    inquiry = get_object_or_404(WebsiteInquiry, id=inquiry_id)
    new_status = request.POST.get('status') or (json.loads(request.body.decode('utf-8')).get('status') if request.content_type == 'application/json' else None)
    if new_status and new_status in dict(WebsiteInquiry.STATUS_CHOICES):
        inquiry.status = new_status
        inquiry.save(update_fields=['status', 'updated_at'])
        return JsonResponse({'success': True, 'status': new_status, 'status_display': inquiry.get_status_display()})
    return JsonResponse({'success': False, 'error': 'Invalid status'}, status=400)


@require_POST
def api_inquiry_delete_view(request, inquiry_id):
    """Delete an inquiry (restricted to owners/developers or staff with delete permission)."""
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=401)
    if not (current_user.is_class_owner or current_user.is_developer or has_permission(current_user, 'can_delete_students')):
        return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to delete inquiries.'}, status=403)
    inquiry = get_object_or_404(WebsiteInquiry, id=inquiry_id)
    inquiry.delete()
    return JsonResponse({'success': True, 'message': 'Inquiry deleted.'})


# =====================================================================
# Website Management & Selective Dynamic System Views
# =====================================================================

def ensure_website_default_data():
    """
    Auto-seeds standard initial records for Website Management ONLY ONCE upon initial deployment.
    If the admin deletes all records (e.g. all toppers, all batches, etc.), they must STAY deleted
    and NOT be resurrected.
    """
    from .models import SystemSetting
    seeded = SystemSetting.objects.filter(key='website_initial_seeded').first()
    if seeded and seeded.value == 'true':
        return

    if not WebsiteBanner.objects.exists():
        WebsiteBanner.objects.create(
            page='ALL',
            badge_text='🔥 ADMISSIONS OPEN 2026–27',
            main_text='New Batches Starting Soon · Limited 30 Seats / Batch',
            detail_text='Admissions are officially open for 8th-10th State Board Foundation, 11th-12th Science Integrated, MHT-CET & NEET-UG Master Batches at Vaijapur, Kopargaon & Yeola campuses.\n\n• Early Bird Merit Scholarship test every Sunday (up to 100% fee concession)\n• Strict limit of 30 students per batch ensures individual doubt solving\n• Complete printed study material & formula books provided on Day 1\n• Free 3-day demo class available before final confirmation',
            cta_text='Book Free 3-Day Demo',
            action_url='#demoModal',
            secondary_text='Explore Batches',
            secondary_url='/batches/',
            is_expandable=True,
            is_active=True,
            highlights=WebsiteBanner.DEFAULT_HIGHLIGHTS,
        )
    else:
        existing_banner = WebsiteBanner.objects.first()
        if existing_banner and not existing_banner.highlights:
            existing_banner.highlights = WebsiteBanner.DEFAULT_HIGHLIGHTS
            existing_banner.save(update_fields=['highlights'])

    if not WebsiteGalleryCategory.objects.exists():
        WebsiteGalleryCategory.objects.bulk_create([
            WebsiteGalleryCategory(name='Campus Infrastructure', slug='campus-infrastructure', sort_order=1),
            WebsiteGalleryCategory(name='Topper Felicitation', slug='topper-felicitation', sort_order=2),
            WebsiteGalleryCategory(name='Science Labs & Classrooms', slug='science-labs-classrooms', sort_order=3),
            WebsiteGalleryCategory(name='Workshops & Seminars', slug='workshops-seminars', sort_order=4),
        ])

    if not WebsiteTopper.objects.exists():
        WebsiteTopper.objects.bulk_create([
            WebsiteTopper(
                student_name='Omkar Patil',
                exam_stream='12th Science · MHT-CET PCM',
                score_text='99.84 %ile',
                score_icon='⚡',
                achievement_badge='Taluka 1st Ranker · COEP Pune Selected',
                quote='The daily worksheet drills & faculty doubt-clearing at Vaijapur campus were the secret behind my 99.84 percentile.',
                avatar_initials='OP',
                avatar_color='avatar-blue',
                sort_order=1,
                is_active=True,
            ),
            WebsiteTopper(
                student_name='Shreya Kulkarni',
                exam_stream='NEET-UG Medical Master',
                score_text='672 / 720',
                score_icon='🎯',
                achievement_badge='Taluka Topper · GMC Aurangabad',
                quote='Full-length proctored mock exams gave me total exam day confidence. Line-by-line NCERT decoding made Biology effortless.',
                avatar_initials='SK',
                avatar_color='avatar-emerald',
                sort_order=2,
                is_active=True,
            ),
            WebsiteTopper(
                student_name='Prathamesh Shinde',
                exam_stream='12th State Board Science',
                score_text='94.60 %',
                score_icon='💎',
                achievement_badge='Dist. Top 10 · Physics & Chemistry Distinction',
                quote='Board syllabus completion by December gave me 3 full months of revision and past 10-year question solving.',
                avatar_initials='PS',
                avatar_color='avatar-purple',
                sort_order=3,
                is_active=True,
            ),
            WebsiteTopper(
                student_name='Ananya Deshmukh',
                exam_stream='10th State Board Foundation',
                score_text='96.80 %',
                score_icon='🌟',
                achievement_badge='Vaijapur Center 1st Ranker · 100/100 Mathematics',
                quote='Foundation batch cleared my basic concepts in 9th and 10th, giving me perfect clarity for high school boards.',
                avatar_initials='AD',
                avatar_color='avatar-amber',
                sort_order=4,
                is_active=True,
            ),
        ])

    if not WebsiteBatchCard.objects.exists():
        WebsiteBatchCard.objects.bulk_create([
            WebsiteBatchCard(
                title='11th & 12th Integrated Science',
                category='science',
                stream_tag='State Board + CET Foundation',
                seats_badge='Limited 30 Seats',
                target_text='Physics, Chemistry, Mathematics & Biology under one roof',
                features='Daily 3-Hour Interactive Concept Lectures\nWeekly Printed DPPs with faculty solutions\nMonthly Cumulative Assessment & Parent Progress Report\nSeparate State Board & Competitive Entrance Modules',
                timing_text='Morning: 7:30 AM – 11:30 AM · Evening: 3:30 PM – 7:30 PM',
                sort_order=1,
                is_active=True,
            ),
            WebsiteBatchCard(
                title='MHT-CET Target 2026 Batch',
                category='entrance',
                stream_tag='Engineering & Pharmacy Entrance',
                seats_badge='Batch Filling Fast',
                target_text='Specialized Speed & Accuracy Drills for COEP/VJTI aspirants',
                features='15 Years MHT-CET chapter-wise question bank dissection\n50+ Full-length online/offline simulated entrance mock drills\nPersonalized performance analytics & state percentile predictor\nSpecial formula shortcut & speed mathematics tricks',
                timing_text='Daily 4.5 Hours + Weekend Mock',
                sort_order=2,
                is_active=True,
            ),
            WebsiteBatchCard(
                title='NEET-UG Medical Master Batch',
                category='entrance',
                stream_tag='Medical Entrance · NEET-UG',
                seats_badge='8 Seats Available',
                target_text='Targeting 650+ Score for Govt. Medical Colleges (MBBS/BDS)',
                features='360/360 Target Biology masterclass with line-by-line NCERT decoding\nPhysics numerical mastery: mechanics, electrodynamics & optics\nOrganic Chemistry reaction mechanisms & physical numerical drills\nOMR test series with strict negative marking discipline',
                timing_text='Daily 5 Hours + Sunday Full-Length Mock (2:00 PM – 5:20 PM)',
                sort_order=3,
                is_active=True,
            ),
            WebsiteBatchCard(
                title='10th State Board Foundation Batch',
                category='foundation',
                stream_tag='Pre-Foundation & High School Excellence',
                seats_badge='Admissions Open',
                target_text='Building rock-solid math & science foundations for high school',
                features='Line-by-line Maharashtra State Board textbook coverage\nHandwritten chapter summary notes & formula sheets\nScience practical concept demonstrations & experiments\nSpecial grammar, Marathi, Hindi & English writing skills coaching',
                timing_text='Evening: 5:00 PM – 8:00 PM',
                sort_order=4,
                is_active=True,
            ),
        ])

    if not WebsitePageMeta.objects.exists():
        WebsitePageMeta.objects.bulk_create([
            WebsitePageMeta(
                page_key='home',
                page_name='Home / Landing Page',
                meta_title='Sutawane Classes · Premier Coaching Institute in Vaijapur, Kopargaon & Yeola',
                meta_desc='Sutawane Classes - Premier Coaching Institute for 8th-10th State Board, 11th-12th Science (PCB/PCM), MHT-CET, NEET & JEE. Proven track record with Taluka & State Rankers.',
                meta_keywords='Sutawane Classes, Coaching Classes Vaijapur, NEET Coaching Vaijapur, MHT-CET Classes Kopargaon, 11th 12th Science Yeola, Best Coaching Center Maharashtra',
                og_title='Sutawane Classes · Excellence in Academic & Competitive Coaching',
                og_desc='Join Sutawane Classes for expert faculty mentorship, comprehensive study material, and consistent top ranks in MHT-CET and NEET.',
            ),
            WebsitePageMeta(
                page_key='batches',
                page_name='Batches & Programs Page',
                meta_title='Academic Programs & Batches 2026–27 · Sutawane Classes',
                meta_desc='Explore our specialized batches for 11th-12th Science, NEET Medical Master, MHT-CET Target Batch, and 8th-10th State Board Foundation. Small batch sizes with individual attention.',
                meta_keywords='Sutawane Batches, 11th Science Admissions, NEET Batch Vaijapur, MHT-CET Crash Course Kopargaon, Class 10 Foundation Batch Yeola',
                og_title='Structured Academic Batches 2026–27 · Sutawane Group',
                og_desc='Limited 30 seats per batch. Check lecture timings, syllabus schedules, and scholarship test dates.',
            ),
            WebsitePageMeta(
                page_key='gallery',
                page_name='Photo & Video Gallery',
                meta_title='Campus & Achievement Gallery · Sutawane Classes',
                meta_desc='Take a visual tour of Sutawane Classes campuses, modern smart classrooms, science labs, annual topper felicitation ceremonies, and student workshops.',
                meta_keywords='Sutawane Classes Gallery, Campus Photos Vaijapur, Toppers Felicitation, Classrooms Infrastructure',
                og_title='Campus Life & Student Achievements · Sutawane Classes',
                og_desc='High-resolution campus photos and felicitation videos from Vaijapur, Kopargaon, and Yeola branches.',
            ),
            WebsitePageMeta(
                page_key='contact',
                page_name='Contact & Campuses Page',
                meta_title='Contact Us & Campus Directory · Sutawane Classes Vaijapur, Kopargaon, Yeola',
                meta_desc='Get campus addresses, phone numbers, Google Map directions, and book free counseling sessions at Sutawane Classes branches.',
                meta_keywords='Sutawane Classes Contact, Vaijapur Campus Address, Kopargaon Branch Phone, Yeola Classes Location',
                og_title='Visit or Contact Sutawane Classes Campuses',
                og_desc='Reach out to Prof. Sutawane Sir and academic counselors. Direct helpline: +91 98814 65883.',
            ),
            WebsitePageMeta(
                page_key='about',
                page_name='About Us Page',
                meta_title='About Sutawane Classes · Heritage, Director Vision & Faculty Excellence',
                meta_desc='Learn about the vision of Founder Prof. Sutawane Sir, our experienced faculty team, teaching methodology, and two decades of academic excellence.',
                meta_keywords='About Sutawane Classes, Prof Sutawane Sir, Best Coaching Philosophy, Faculty Team',
                og_title='The Sutawane Legacy · Empowering Students Across Maharashtra',
                og_desc='Over two decades of mentoring doctors, engineers, and academic leaders.',
            ),
        ])

    if not WebsiteCampus.objects.exists():
        WebsiteCampus.objects.bulk_create([
            WebsiteCampus(
                campus_key='vaijapur',
                name='Vaijapur Main Campus',
                badge='Head Office & Central Learning Center',
                icon='🏛️',
                person_name='Prof. Sutawane Sir',
                person_role='Founder & Academic Director',
                address='Ladgaon Road, Niwara Nagari, Near Dongare Hospital, Vaijapur',
                district='Dist. Chhatrapati Sambhajinagar - 423701',
                phone='+91 98814 65883',
                phone_raw='9881465883',
                hours='Monday to Saturday: 7:30 AM – 8:00 PM',
                hours_sub='Sunday: 8:00 AM – 1:00 PM',
                map_heading='Find Our Vaijapur Main Campus',
                map_subdesc='Located on Ladgaon Road, Niwara Nagari, Near Dongare Hospital in Vaijapur. Peaceful, secure, and accessible learning environment.',
                map_embed_url='https://maps.google.com/maps?q=Ladgaon%20Road,%20Niwara%20Nagari,%20Near%20Dongare%20Hospital,%20Vaijapur,%20Maharashtra&t=&z=15&ie=UTF8&iwloc=&output=embed',
                map_direct_url='https://maps.google.com/?q=Ladgaon+Road+Niwara+Nagari+Near+Dongare+Hospital+Vaijapur',
                sort_order=1,
                is_active=True,
            ),
            WebsiteCampus(
                campus_key='kopargaon',
                name='Kopargaon Campus',
                badge='Premier Science & MHT-CET Wing',
                icon='🏢',
                person_name='Prof. Sutawane Sir',
                person_role='Academic Director & Faculty Lead',
                address='Near Shivaji Chowk, Main Road, Kopargaon',
                district='Dist. Ahmednagar - 423601',
                phone='+91 98814 65883',
                phone_raw='9881465883',
                hours='Monday to Saturday: 8:00 AM – 7:30 PM',
                hours_sub='Sunday: 8:30 AM – 12:30 PM',
                map_heading='Find Our Kopargaon Campus',
                map_subdesc='Located near Shivaji Chowk on Main Road in Kopargaon. Prime central location with modern smart lecture halls.',
                map_embed_url='https://maps.google.com/maps?q=Shivaji%20Chowk,%20Kopargaon,%20Maharashtra&t=&z=15&ie=UTF8&iwloc=&output=embed',
                map_direct_url='https://maps.google.com/?q=Shivaji+Chowk+Kopargaon+Maharashtra',
                sort_order=2,
                is_active=True,
            ),
            WebsiteCampus(
                campus_key='yeola',
                name='Yeola Campus',
                badge='Academic Coaching & Foundation Wing',
                icon='🏢',
                person_name='Prof. Sutawane Sir',
                person_role='Academic Director & Faculty Lead',
                address='Near Civil Court, Main Road, Yeola',
                district='Dist. Nashik - 423401',
                phone='+91 98814 65883',
                phone_raw='9881465883',
                hours='Monday to Saturday: 8:00 AM – 7:30 PM',
                hours_sub='Sunday: 8:30 AM – 12:30 PM',
                map_heading='Find Our Yeola Campus',
                map_subdesc='Located near Civil Court on Main Road in Yeola. Dedicated classrooms and personalized academic care.',
                map_embed_url='https://maps.google.com/maps?q=Civil%20Court,%20Yeola,%20Maharashtra&t=&z=15&ie=UTF8&iwloc=&output=embed',
                map_direct_url='https://maps.google.com/?q=Civil+Court+Yeola+Maharashtra',
                sort_order=3,
                is_active=True,
            ),
        ])

    SystemSetting.objects.update_or_create(
        key='website_initial_seeded',
        defaults={'value': 'true'}
    )


def parse_youtube_url(url):
    """
    Extracts video ID from any YouTube format (watch, youtu.be, shorts, embed, m.youtube)
    and returns official YouTube watch URL, embeddable URL, and high-res YouTube thumbnail URL.
    """
    if not url:
        return {'is_youtube': False, 'video_id': None, 'watch_url': '', 'embed_url': '', 'thumbnail_url': None}

    import re
    m = re.search(r'(?:youtube\.com\/(?:watch\?.*v=|embed\/|shorts\/|v\/|live\/)|youtu\.be\/)([a-zA-Z0-9_-]{11})', url)
    if m:
        vid_id = m.group(1)
        return {
            'is_youtube': True,
            'video_id': vid_id,
            'watch_url': f"https://www.youtube.com/watch?v={vid_id}",
            'embed_url': f"https://www.youtube.com/embed/{vid_id}?autoplay=1&rel=0&enablejsapi=1",
            'thumbnail_url': f"https://img.youtube.com/vi/{vid_id}/hqdefault.jpg",
            'hq_thumbnail_url': f"https://img.youtube.com/vi/{vid_id}/hqdefault.jpg",
        }
    return {'is_youtube': False, 'video_id': None, 'watch_url': url, 'embed_url': url, 'thumbnail_url': None}


def optimize_and_save_gallery_image(file_obj, subfolder='photos', max_dimension=1920, quality=85, generate_thumb=True):
    """
    WhatsApp-Style Intelligent Lossless Image Compression Engine.
    1. Corrects mobile EXIF rotation (so photos taken on phones are never sideways).
    2. Resamples high-res photos down to max_dimension (1920px Full HD) with LANCZOS anti-aliasing.
    3. Converts RGB/RGBA cleanly and saves progressive high-quality JPEG/WebP.
    4. Achieves 70%-90% file size reduction with ZERO human-visible loss of sharpness/clarity.
    5. Concurrently generates a fast 480x320 thumbnail for instant grid loading.
    Returns: (main_url, thumb_url)
    """
    from PIL import Image, ImageOps

    ext = os.path.splitext(file_obj.name)[1].lower() or '.jpg'
    allowed_exts = ('.png', '.jpg', '.jpeg', '.webp', '.gif')
    if ext not in allowed_exts:
        raise ValueError("Only image files (.png, .jpg, .jpeg, .webp, .gif) are supported.")
    if file_obj.size > 25 * 1024 * 1024:
        raise ValueError("Image file size must not exceed 25 MB.")

    target_dir = os.path.join(str(settings.MEDIA_ROOT), 'website', 'gallery', subfolder)
    os.makedirs(target_dir, exist_ok=True)
    thumb_dir = os.path.join(str(settings.MEDIA_ROOT), 'website', 'gallery', 'thumbnails')
    os.makedirs(thumb_dir, exist_ok=True)

    timestamp = int(datetime.now().timestamp() * 1000)
    base_token = f"{subfolder}_{timestamp}_{uuid.uuid4().hex[:8]}"

    try:
        file_obj.seek(0)
        verify_img = Image.open(file_obj)
        verify_img.verify()
        file_obj.seek(0)
        img = Image.open(file_obj)
        img.load()

        # 1. Correct mobile EXIF orientation
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass

        # 2. Check dimensions and scale down if needed
        w, h = img.size
        if w > max_dimension or h > max_dimension:
            img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

        # 3. Handle color modes
        output_format = 'JPEG'
        save_ext = '.jpg'
        if ext == '.webp':
            output_format = 'WEBP'
            save_ext = '.webp'
        elif ext == '.png' and img.mode in ('RGBA', 'LA'):
            output_format = 'PNG'
            save_ext = '.png'
        else:
            if img.mode in ('RGBA', 'LA', 'P'):
                background = Image.new('RGB', img.size, (255, 255, 255))
                if img.mode == 'P':
                    img = img.convert('RGBA')
                background.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
                img = background
            elif img.mode != 'RGB':
                img = img.convert('RGB')

        filename = f"{base_token}{save_ext}"
        dest_path = os.path.join(target_dir, filename)

        if output_format == 'JPEG':
            img.save(dest_path, format='JPEG', quality=quality, optimize=True, progressive=True)
        elif output_format == 'WEBP':
            img.save(dest_path, format='WEBP', quality=quality, method=6)
        else:
            img.save(dest_path, format='PNG', optimize=True)

        main_url = f"/media/website/gallery/{subfolder}/{filename}"
        thumb_url = None

        # 4. Generate lightweight thumbnail if requested
        if generate_thumb:
            thumb_img = img.copy()
            thumb_img.thumbnail((480, 320), Image.Resampling.LANCZOS)
            thumb_filename = f"thumb_{base_token}{save_ext}"
            thumb_dest_path = os.path.join(thumb_dir, thumb_filename)
            if output_format == 'JPEG':
                thumb_img.save(thumb_dest_path, format='JPEG', quality=80, optimize=True)
            elif output_format == 'WEBP':
                thumb_img.save(thumb_dest_path, format='WEBP', quality=80)
            else:
                thumb_img.save(thumb_dest_path, format='PNG', optimize=True)
            thumb_url = f"/media/website/gallery/thumbnails/{thumb_filename}"

        return main_url, thumb_url

    except Exception as exc:
        raise ValueError("Invalid or corrupted image file.") from exc


def save_website_gallery_file(file_obj, subfolder='photos'):
    """
    Saves an uploaded image or thumbnail with WhatsApp-style compression.
    """
    main_url, _ = optimize_and_save_gallery_image(file_obj, subfolder=subfolder)
    return main_url
def _format_file_size_display(size_in_bytes):
    if not size_in_bytes:
        return ""
    if size_in_bytes < 1024:
        return f"{size_in_bytes} B"
    elif size_in_bytes < 1024 * 1024:
        return f"{size_in_bytes / 1024:.1f} KB"
    else:
        return f"{size_in_bytes / (1024 * 1024):.1f} MB"


def website_management_view(request):
    """
    Website Management Dashboard View.
    Allows Class Owner and Developer to manage dynamic sections:
    Announcement Banners, Toppers, Active Batches, Gallery Items, Website Campuses, and SEO Metadata.
    Completely isolated from software operational branches, courses, and accounting.
    """
    current_user = getattr(request, 'current_user', None)
    if not current_user:
        user_id = request.session.get('user_id')
        if user_id:
            current_user = User.objects.filter(id=user_id, is_active=True).first()

    if not current_user:
        return redirect('login')

    if not (current_user.is_class_owner or current_user.is_developer):
        messages.error(request, "Access Denied: Website Management is reserved for Class Owners and Developers.")
        return redirect('dashboard')

    # Ensure default seeds are present
    ensure_website_default_data()

    active_tab = request.GET.get('tab', 'home')

    # Handle Form POST Actions
    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'add_notification':
            title = request.POST.get('title', '').strip()
            content = _sanitize_rich_html(request.POST.get('content', '').strip())
            is_active = request.POST.get('is_active') == 'on' or request.POST.get('is_active') == 'true'
            is_pinned = request.POST.get('is_pinned') == 'on' or request.POST.get('is_pinned') == 'true'
            try:
                sort_order = int(request.POST.get('sort_order', 0) or 0)
            except (ValueError, TypeError):
                sort_order = 0

            if not title:
                messages.error(request, "Notification title is required.")
                return redirect(f"{request.path}?tab=home")

            files = request.FILES.getlist('documents')
            for uploaded_file in files:
                try:
                    _validate_uploaded_document(uploaded_file, allowed_exts=ALLOWED_NOTICE_DOC_EXTS, max_bytes=10 * 1024 * 1024)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect(f"{request.path}?tab=home")

            notif = WebsiteNotification.objects.create(
                title=title,
                content=content,
                is_active=is_active,
                is_pinned=is_pinned,
                sort_order=sort_order,
            )

            # Upload attached documents
            for uploaded_file in files:
                size_str = _format_file_size_display(uploaded_file.size)
                WebsiteNotificationDocument.objects.create(
                    notification=notif,
                    file=uploaded_file,
                    file_name=uploaded_file.name,
                    file_size=size_str,
                )

            invalidate_global_context_cache()
            messages.success(request, f"Notice '{title}' published successfully!")
            return redirect(f"{request.path}?tab=home")

        elif action == 'edit_notification':
            notif_id = request.POST.get('notification_id', '').strip()
            notif = WebsiteNotification.objects.filter(id=notif_id).first()
            if not notif:
                messages.error(request, "Notice not found.")
                return redirect(f"{request.path}?tab=home")

            title = request.POST.get('title', '').strip()
            content = _sanitize_rich_html(request.POST.get('content', '').strip())
            is_active = request.POST.get('is_active') == 'on' or request.POST.get('is_active') == 'true'
            is_pinned = request.POST.get('is_pinned') == 'on' or request.POST.get('is_pinned') == 'true'
            try:
                sort_order = int(request.POST.get('sort_order', 0) or 0)
            except (ValueError, TypeError):
                sort_order = 0

            if not title:
                messages.error(request, "Notice title cannot be empty.")
                return redirect(f"{request.path}?tab=home")

            files = request.FILES.getlist('documents')
            for uploaded_file in files:
                try:
                    _validate_uploaded_document(uploaded_file, allowed_exts=ALLOWED_NOTICE_DOC_EXTS, max_bytes=10 * 1024 * 1024)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    return redirect(f"{request.path}?tab=home")

            notif.title = title
            notif.content = content
            notif.is_active = is_active
            notif.is_pinned = is_pinned
            notif.sort_order = sort_order
            notif.save()

            # Upload new attached documents
            for uploaded_file in files:
                size_str = _format_file_size_display(uploaded_file.size)
                WebsiteNotificationDocument.objects.create(
                    notification=notif,
                    file=uploaded_file,
                    file_name=uploaded_file.name,
                    file_size=size_str,
                )

            invalidate_global_context_cache()
            messages.success(request, f"Notice '{title}' updated successfully!")
            return redirect(f"{request.path}?tab=home")

        elif action == 'delete_notification':
            notif_id = request.POST.get('notification_id', '').strip()
            notif = WebsiteNotification.objects.filter(id=notif_id).first()
            if notif:
                for doc in notif.documents.all():
                    if doc.file:
                        try:
                            doc.file.delete(save=False)
                        except Exception:
                            pass
                title = notif.title
                notif.delete()
                invalidate_global_context_cache()
                messages.success(request, f"Notice '{title}' deleted successfully!")
            else:
                messages.error(request, "Notice not found.")
            return redirect(f"{request.path}?tab=home")

        elif action == 'delete_notification_doc':
            doc_id = request.POST.get('document_id', '').strip()
            doc = WebsiteNotificationDocument.objects.filter(id=doc_id).first()
            if doc:
                file_name = doc.file_name
                try:
                    if doc.file:
                        doc.file.delete(save=False)
                except Exception:
                    pass
                doc.delete()
                invalidate_global_context_cache()
                messages.success(request, f"Document '{file_name}' removed successfully!")
            return redirect(f"{request.path}?tab=home")

        elif action == 'toggle_notification':
            notif_id = request.POST.get('notification_id', '').strip()
            notif = WebsiteNotification.objects.filter(id=notif_id).first()
            if notif:
                notif.is_active = not notif.is_active
                notif.save(update_fields=['is_active'])
                invalidate_global_context_cache()
                state = "activated" if notif.is_active else "hidden"
                messages.success(request, f"Notice '{notif.title}' is now {state}.")
            return redirect(f"{request.path}?tab=home")

        elif action == 'save_banner':
            banner = WebsiteBanner.objects.first()
            if not banner:
                banner = WebsiteBanner()
            banner.badge_text = request.POST.get('badge_text', '🔥 ADMISSIONS OPEN 2026–27').strip()
            banner.main_text = request.POST.get('main_text', '').strip()
            banner.detail_text = request.POST.get('detail_text', '').strip()
            banner.cta_text = request.POST.get('cta_text', 'Book Free Demo').strip()
            banner.action_url = request.POST.get('action_url', '#demoModal').strip()
            banner.secondary_url = request.POST.get('secondary_url', '/batches/').strip()
            banner.secondary_text = request.POST.get('secondary_text', 'Explore Batches').strip()
            banner.is_expandable = request.POST.get('is_expandable') == 'on' or request.POST.get('is_expandable') == 'true'
            banner.is_active = request.POST.get('is_active') == 'on' or request.POST.get('is_active') == 'true'

            # Read dynamic highlight cards
            highlights_list = []
            default_colors = ['indigo', 'amber', 'purple', 'rose']
            default_icons = ['📅', '🏆', '👥', '📞']
            for i in range(1, 5):
                t = request.POST.get(f'hl_{i}_title', '').strip()
                v = request.POST.get(f'hl_{i}_val', '').strip()
                ic = request.POST.get(f'hl_{i}_icon', '').strip() or default_icons[i-1]
                if t or v:
                    highlights_list.append({
                        'icon': ic,
                        'title': t,
                        'value': v,
                        'color': default_colors[i-1]
                    })
            banner.highlights = highlights_list if highlights_list else WebsiteBanner.DEFAULT_HIGHLIGHTS
            banner.save()
            invalidate_global_context_cache()
            messages.success(request, "Announcement Banner updated successfully!")
            return redirect(f"{request.path}?tab=home")

        elif action == 'add_topper':
            try:
                topper_sort = int(request.POST.get('sort_order', 0) or 0)
            except (ValueError, TypeError):
                topper_sort = 0
            WebsiteTopper.objects.create(
                student_name=request.POST.get('student_name', '').strip(),
                exam_stream=request.POST.get('exam_stream', '').strip(),
                score_text=request.POST.get('score_text', '').strip(),
                score_icon=request.POST.get('score_icon', '⚡').strip() or '⚡',
                achievement_badge=request.POST.get('achievement_badge', '').strip(),
                quote=request.POST.get('quote', '').strip() or None,
                avatar_initials=request.POST.get('avatar_initials', 'ST').strip().upper()[:4] or 'ST',
                avatar_color=request.POST.get('avatar_color', 'avatar-blue').strip() or 'avatar-blue',
                sort_order=topper_sort,
                is_active=request.POST.get('is_active') in ('on', 'true', '1'),
            )
            invalidate_global_context_cache()
            messages.success(request, "New Topper added successfully!")
            return redirect(f"{request.path}?tab=home")

        elif action == 'edit_topper':
            topper_id = request.POST.get('topper_id')
            topper = get_object_or_404(WebsiteTopper, id=topper_id)
            topper.student_name = request.POST.get('student_name', '').strip()
            topper.exam_stream = request.POST.get('exam_stream', '').strip()
            topper.score_text = request.POST.get('score_text', '').strip()
            topper.score_icon = request.POST.get('score_icon', '⚡').strip() or '⚡'
            topper.achievement_badge = request.POST.get('achievement_badge', '').strip()
            topper.quote = request.POST.get('quote', '').strip() or None
            topper.avatar_initials = request.POST.get('avatar_initials', 'ST').strip().upper()[:4] or 'ST'
            topper.avatar_color = request.POST.get('avatar_color', 'avatar-blue').strip() or 'avatar-blue'
            try:
                topper.sort_order = int(request.POST.get('sort_order', 0) or 0)
            except (ValueError, TypeError):
                pass
            topper.is_active = request.POST.get('is_active') in ('on', 'true', '1')
            topper.save()
            invalidate_global_context_cache()
            messages.success(request, f"Topper '{topper.student_name}' updated successfully!")
            return redirect(f"{request.path}?tab=home")

        elif action == 'delete_topper':
            topper_id = request.POST.get('topper_id')
            topper = get_object_or_404(WebsiteTopper, id=topper_id)
            topper.delete()
            invalidate_global_context_cache()
            messages.success(request, "Topper deleted successfully.")
            return redirect(f"{request.path}?tab=home")

        elif action == 'add_batch':
            is_active_val = request.POST.get('is_active') in ('on', 'true', '1')
            is_featured_val = request.POST.get('is_featured') in ('on', 'true', '1')
            try:
                batch_sort = int(request.POST.get('sort_order', 0) or 0)
            except (ValueError, TypeError):
                batch_sort = 0
            WebsiteBatchCard.objects.create(
                title=request.POST.get('title', '').strip(),
                category=request.POST.get('category', 'science'),
                stream_tag=request.POST.get('stream_tag', '').strip(),
                seats_badge=request.POST.get('seats_badge', 'Seats Available').strip(),
                target_text=request.POST.get('target_text', '').strip(),
                features=request.POST.get('features', '').strip(),
                timing_text=request.POST.get('timing_text', '').strip(),
                sort_order=batch_sort,
                is_active=is_active_val,
                is_featured=is_featured_val,
                featured_tag=request.POST.get('featured_tag', '').strip(),
            )
            invalidate_global_context_cache()
            messages.success(request, "New academic batch card created successfully!")
            return redirect(f"{request.path}?tab=batches")

        elif action == 'edit_batch':
            batch_id = request.POST.get('batch_id')
            batch = get_object_or_404(WebsiteBatchCard, id=batch_id)
            batch.title = request.POST.get('title', '').strip()
            batch.category = request.POST.get('category', 'science')
            batch.stream_tag = request.POST.get('stream_tag', '').strip()
            batch.seats_badge = request.POST.get('seats_badge', '').strip()
            batch.target_text = request.POST.get('target_text', '').strip()
            batch.features = request.POST.get('features', '').strip()
            batch.timing_text = request.POST.get('timing_text', '').strip()
            try:
                batch.sort_order = int(request.POST.get('sort_order', 0) or 0)
            except (ValueError, TypeError):
                pass
            batch.is_active = request.POST.get('is_active') in ('on', 'true', '1')
            batch.is_featured = request.POST.get('is_featured') in ('on', 'true', '1')
            batch.featured_tag = request.POST.get('featured_tag', '').strip()
            batch.save()
            invalidate_global_context_cache()
            messages.success(request, f"Batch '{batch.title}' updated successfully!")
            return redirect(f"{request.path}?tab=batches")

        elif action == 'toggle_batch_active':
            batch_id = request.POST.get('batch_id')
            batch = get_object_or_404(WebsiteBatchCard, id=batch_id)
            batch.is_active = not batch.is_active
            batch.save()
            invalidate_global_context_cache()
            status_text = "displayed on the website" if batch.is_active else "hidden from the website"
            messages.success(request, f"Batch '{batch.title}' is now {status_text}.")
            return redirect(f"{request.path}?tab=batches")

        elif action == 'delete_batch':
            batch_id = request.POST.get('batch_id')
            batch = get_object_or_404(WebsiteBatchCard, id=batch_id)
            batch_title = batch.title
            batch.delete()
            invalidate_global_context_cache()
            messages.success(request, f"Batch '{batch_title}' deleted successfully.")
            return redirect(f"{request.path}?tab=batches")

        elif action == 'add_gallery':
            title = request.POST.get('title', '').strip()
            media_type = request.POST.get('media_type', 'IMAGE')
            category_val = request.POST.get('category', '').strip()
            cat_ref = WebsiteGalleryCategory.objects.filter(
                Q(id=category_val) | Q(name__iexact=category_val) | Q(slug__iexact=category_val)
            ).first()
            category_name = cat_ref.name if cat_ref else (category_val or 'Campus Infrastructure')
            caption = request.POST.get('caption', '').strip() or None
            sort_order = _parse_safe_int(request.POST.get('sort_order', 0), default=0)
            is_active = request.POST.get('is_active') == 'on' or request.POST.get('is_active') == 'true'

            file_url = ''
            thumbnail_url = None

            if media_type == 'IMAGE':
                if 'image_file' in request.FILES and request.FILES['image_file']:
                    try:
                        file_url, thumbnail_url = optimize_and_save_gallery_image(request.FILES['image_file'], subfolder='photos')
                    except Exception as e:
                        messages.error(request, f"Photo upload error: {str(e)}")
                        return redirect(f"{request.path}?tab=gallery")
                else:
                    file_url = request.POST.get('file_url_fallback', '').strip() or request.POST.get('file_url', '').strip()

                if not file_url:
                    messages.error(request, "Please choose an image file to upload.")
                    return redirect(f"{request.path}?tab=gallery")
            else: # VIDEO
                raw_video_url = request.POST.get('video_url', '').strip() or request.POST.get('file_url', '').strip()
                if not raw_video_url:
                    messages.error(request, "Please provide a valid video link.")
                    return redirect(f"{request.path}?tab=gallery")

                yt_info = parse_youtube_url(raw_video_url)
                if yt_info['is_youtube']:
                    file_url = yt_info['watch_url']
                    thumbnail_url = yt_info['thumbnail_url']
                else:
                    file_url = raw_video_url

                if 'thumbnail_file' in request.FILES and request.FILES['thumbnail_file']:
                    try:
                        custom_thumb, _ = optimize_and_save_gallery_image(request.FILES['thumbnail_file'], subfolder='thumbnails', max_dimension=800, generate_thumb=False)
                        thumbnail_url = custom_thumb
                    except Exception as e:
                        messages.warning(request, f"Thumbnail upload warning: {str(e)}")
                elif request.POST.get('thumbnail_url', '').strip():
                    thumbnail_url = request.POST.get('thumbnail_url', '').strip()

            WebsiteGalleryItem.objects.create(
                title=title,
                media_type=media_type,
                category=category_name,
                category_ref=cat_ref,
                file_url=file_url,
                thumbnail_url=thumbnail_url,
                caption=caption,
                sort_order=sort_order,
                is_active=is_active,
            )
            messages.success(request, f"Campus gallery item '{title}' added successfully!")
            return redirect(f"{request.path}?tab=gallery")

        elif action == 'edit_gallery':
            item_id = request.POST.get('item_id')
            item = get_object_or_404(WebsiteGalleryItem, id=item_id)
            media_type = request.POST.get('media_type', item.media_type)
            item.title = request.POST.get('title', '').strip() or item.title
            item.media_type = media_type
            category_val = request.POST.get('category', '').strip()
            if category_val:
                cat_ref = WebsiteGalleryCategory.objects.filter(
                    Q(id=category_val) | Q(name__iexact=category_val) | Q(slug__iexact=category_val)
                ).first()
                item.category = cat_ref.name if cat_ref else category_val
                item.category_ref = cat_ref
            item.caption = request.POST.get('caption', '').strip() or None
            item.sort_order = _parse_safe_int(request.POST.get('sort_order', item.sort_order), default=item.sort_order)
            item.is_active = request.POST.get('is_active') == 'on' or request.POST.get('is_active') == 'true'

            if media_type == 'IMAGE':
                if 'image_file' in request.FILES and request.FILES['image_file']:
                    try:
                        new_file_url, new_thumb_url = optimize_and_save_gallery_image(request.FILES['image_file'], subfolder='photos')
                        if item.file_url and item.file_url.startswith('/media/website/gallery/'):
                            rel_p = item.file_url.replace('/media/', '', 1)
                            disk_p = os.path.join(str(settings.MEDIA_ROOT), rel_p.replace('/', os.sep))
                            if os.path.exists(disk_p):
                                try:
                                    os.remove(disk_p)
                                except Exception:
                                    pass
                        if item.thumbnail_url and item.thumbnail_url.startswith('/media/website/gallery/'):
                            rel_t = item.thumbnail_url.replace('/media/', '', 1)
                            disk_t = os.path.join(str(settings.MEDIA_ROOT), rel_t.replace('/', os.sep))
                            if os.path.exists(disk_t):
                                try:
                                    os.remove(disk_t)
                                except Exception:
                                    pass
                        item.file_url = new_file_url
                        if new_thumb_url:
                            item.thumbnail_url = new_thumb_url
                    except Exception as e:
                        messages.error(request, f"Photo upload error: {str(e)}")
                        return redirect(f"{request.path}?tab=gallery")
                elif request.POST.get('file_url_fallback', '').strip():
                    item.file_url = request.POST.get('file_url_fallback', '').strip()
            else: # VIDEO
                raw_video_url = request.POST.get('video_url', '').strip() or request.POST.get('file_url', '').strip()
                if raw_video_url:
                    yt_info = parse_youtube_url(raw_video_url)
                    if yt_info['is_youtube']:
                        item.file_url = yt_info['watch_url']
                        if not item.thumbnail_url or 'youtube.com' in item.thumbnail_url or 'ytimg.com' in item.thumbnail_url:
                            item.thumbnail_url = yt_info['thumbnail_url']
                    else:
                        item.file_url = raw_video_url

                if 'thumbnail_file' in request.FILES and request.FILES['thumbnail_file']:
                    try:
                        new_custom_thumb, _ = optimize_and_save_gallery_image(request.FILES['thumbnail_file'], subfolder='thumbnails', max_dimension=800, generate_thumb=False)
                        item.thumbnail_url = new_custom_thumb
                    except Exception as e:
                        messages.warning(request, f"Thumbnail upload warning: {str(e)}")
                elif request.POST.get('thumbnail_url', '').strip():
                    item.thumbnail_url = request.POST.get('thumbnail_url', '').strip()

            item.save()
            messages.success(request, f"Gallery item '{item.title}' updated successfully!")
            return redirect(f"{request.path}?tab=gallery")

        elif action == 'delete_gallery':
            item_id = request.POST.get('item_id')
            item = get_object_or_404(WebsiteGalleryItem, id=item_id)
            if item.file_url and item.file_url.startswith('/media/website/gallery/'):
                rel_p = item.file_url.replace('/media/', '', 1)
                disk_p = os.path.join(str(settings.MEDIA_ROOT), rel_p.replace('/', os.sep))
                if os.path.exists(disk_p):
                    try:
                        os.remove(disk_p)
                    except Exception:
                        pass
            if item.thumbnail_url and item.thumbnail_url.startswith('/media/website/gallery/'):
                rel_t = item.thumbnail_url.replace('/media/', '', 1)
                disk_t = os.path.join(str(settings.MEDIA_ROOT), rel_t.replace('/', os.sep))
                if os.path.exists(disk_t):
                    try:
                        os.remove(disk_t)
                    except Exception:
                        pass
            item.delete()
            messages.success(request, "Gallery item deleted.")
            return redirect(f"{request.path}?tab=gallery")

        elif action == 'create_gallery_category':
            cat_name = request.POST.get('category_name', '').strip()
            is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('is_ajax') == '1'

            if not cat_name:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Category name cannot be empty.'}, status=400)
                messages.error(request, 'Category name cannot be empty.')
                return redirect(f"{request.path}?tab=gallery")

            existing = WebsiteGalleryCategory.objects.filter(name__iexact=cat_name).first()
            if existing:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': f"Category '{existing.name}' already exists."}, status=400)
                messages.warning(request, f"Category '{existing.name}' already exists.")
                return redirect(f"{request.path}?tab=gallery")

            cat = WebsiteGalleryCategory.objects.create(
                name=cat_name,
                sort_order=WebsiteGalleryCategory.objects.count() + 1,
                is_active=True
            )
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': f"Category '{cat.name}' created successfully.",
                    'category': {
                        'id': str(cat.id),
                        'name': cat.name,
                        'slug': cat.slug,
                        'item_count': 0,
                    }
                })
            messages.success(request, f"Category '{cat.name}' created successfully!")
            return redirect(f"{request.path}?tab=gallery")

        elif action == 'update_gallery_category':
            cat_id = request.POST.get('category_id')
            cat_name = request.POST.get('category_name', '').strip()
            is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('is_ajax') == '1'

            if not cat_name:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Category name cannot be empty.'}, status=400)
                messages.error(request, 'Category name cannot be empty.')
                return redirect(f"{request.path}?tab=gallery")

            cat = get_object_or_404(WebsiteGalleryCategory, id=cat_id)
            existing = WebsiteGalleryCategory.objects.filter(name__iexact=cat_name).exclude(id=cat_id).first()
            if existing:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': f"Another category named '{existing.name}' already exists."}, status=400)
                messages.error(request, f"Another category named '{existing.name}' already exists.")
                return redirect(f"{request.path}?tab=gallery")

            old_name = cat.name
            old_slug = cat.slug
            cat.name = cat_name
            import re
            cat.slug = re.sub(r'[^a-zA-Z0-9]+', '-', cat_name.lower()).strip('-') or f"cat-{cat.id[:8]}"
            cat.save()

            WebsiteGalleryItem.objects.filter(
                Q(category_ref=cat) | Q(category=old_name) | Q(category=old_slug)
            ).update(category=cat.name, category_ref=cat)

            item_count = WebsiteGalleryItem.objects.filter(
                Q(category_ref=cat) | Q(category=cat.name) | Q(category=cat.slug)
            ).count()

            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': f"Category updated to '{cat.name}'.",
                    'category': {
                        'id': str(cat.id),
                        'name': cat.name,
                        'slug': cat.slug,
                        'item_count': item_count,
                    }
                })
            messages.success(request, f"Category updated to '{cat.name}'!")
            return redirect(f"{request.path}?tab=gallery")

        elif action == 'delete_gallery_category':
            cat_id = request.POST.get('category_id')
            is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('is_ajax') == '1'
            cat = get_object_or_404(WebsiteGalleryCategory, id=cat_id)

            item_count = WebsiteGalleryItem.objects.filter(
                Q(category_ref=cat) | Q(category=cat.name) | Q(category=cat.slug)
            ).count()

            if item_count > 0:
                err_msg = (
                    f"Cannot delete category '{cat.name}': It is linked to {item_count} recorded gallery photo(s) / video(s). "
                    f"Categories with existing media items are protected to preserve gallery grouping. You can rename it instead."
                )
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect(f"{request.path}?tab=gallery")

            cat_name = cat.name
            cat.delete()
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': f"Category '{cat_name}' deleted successfully."
                })
            messages.success(request, f"Category '{cat_name}' deleted successfully.")
            return redirect(f"{request.path}?tab=gallery")

        elif action == 'add_campus':
            WebsiteCampus.objects.create(
                campus_key=request.POST.get('campus_key', '').strip().lower(),
                name=request.POST.get('name', '').strip(),
                badge=request.POST.get('badge', '').strip(),
                icon=request.POST.get('icon', '🏢').strip(),
                person_name=request.POST.get('person_name', '').strip(),
                person_role=request.POST.get('person_role', '').strip(),
                address=request.POST.get('address', '').strip(),
                district=request.POST.get('district', '').strip(),
                phone=request.POST.get('phone', '').strip(),
                hours=request.POST.get('hours', '').strip(),
                hours_sub=request.POST.get('hours_sub', '').strip(),
                map_embed_url=request.POST.get('map_embed_url', '').strip() or None,
                map_direct_url=request.POST.get('map_direct_url', '').strip() or None,
                sort_order=_parse_safe_int(request.POST.get('sort_order', 0), default=0),
                is_active=request.POST.get('is_active') == 'on',
            )
            invalidate_global_context_cache()
            messages.success(request, "Website campus directory entry added successfully!")
            return redirect(f"{request.path}?tab=contact")

        elif action == 'edit_campus':
            campus_id = request.POST.get('campus_id')
            campus = get_object_or_404(WebsiteCampus, id=campus_id)
            campus.name = request.POST.get('name', '').strip()
            campus.badge = request.POST.get('badge', '').strip()
            campus.icon = request.POST.get('icon', '🏢').strip()
            campus.person_name = request.POST.get('person_name', '').strip()
            campus.person_role = request.POST.get('person_role', '').strip()
            campus.address = request.POST.get('address', '').strip()
            campus.district = request.POST.get('district', '').strip()
            campus.phone = request.POST.get('phone', '').strip()
            campus.hours = request.POST.get('hours', '').strip()
            campus.hours_sub = request.POST.get('hours_sub', '').strip()
            campus.map_embed_url = request.POST.get('map_embed_url', '').strip() or None
            campus.map_direct_url = request.POST.get('map_direct_url', '').strip() or None
            campus.sort_order = _parse_safe_int(request.POST.get('sort_order', campus.sort_order), default=campus.sort_order)
            campus.is_active = request.POST.get('is_active') == 'on'
            campus.save()
            invalidate_global_context_cache()
            messages.success(request, f"Website campus '{campus.name}' updated successfully!")
            return redirect(f"{request.path}?tab=contact")

        elif action == 'delete_campus':
            campus_id = request.POST.get('campus_id')
            campus = get_object_or_404(WebsiteCampus, id=campus_id)
            campus.delete()
            invalidate_global_context_cache()
            messages.success(request, "Website campus entry deleted.")
            return redirect(f"{request.path}?tab=contact")

        elif action == 'save_seo_meta':
            page_key = request.POST.get('page_key')
            meta_obj = get_object_or_404(WebsitePageMeta, page_key=page_key)
            meta_obj.meta_title = request.POST.get('meta_title', '').strip()
            meta_obj.meta_desc = request.POST.get('meta_desc', '').strip()
            meta_obj.meta_keywords = request.POST.get('meta_keywords', '').strip()
            meta_obj.og_title = request.POST.get('og_title', '').strip() or None
            meta_obj.og_desc = request.POST.get('og_desc', '').strip() or None
            meta_obj.save()
            messages.success(request, f"SEO Meta settings for '{meta_obj.page_name}' saved successfully!")
            return redirect(f"{request.path}?tab=seo&page={page_key}")

    # Fetch Data
    notifications = list(WebsiteNotification.objects.prefetch_related('documents').order_by('-is_pinned', 'sort_order', '-created_at'))
    banner = WebsiteBanner.objects.first()
    toppers = WebsiteTopper.objects.all().order_by('sort_order', '-created_at')
    batches = WebsiteBatchCard.objects.all().order_by('sort_order', 'id')
    gallery_items = WebsiteGalleryItem.objects.all().order_by('sort_order', '-created_at')
    gallery_categories = list(WebsiteGalleryCategory.objects.annotate(
        item_count=Count('gallery_items')
    ).order_by('sort_order', 'name'))
    campuses = WebsiteCampus.objects.all().order_by('sort_order', 'name')
    page_metas = {pm.page_key: pm for pm in WebsitePageMeta.objects.all()}
    selected_seo_page = request.GET.get('page', 'home')
    current_seo_meta = page_metas.get(selected_seo_page) or page_metas.get('home')

    context = {
        'page_title': 'Website Management',
        'active_menu': 'website_management',
        'active_tab': active_tab,
        'notifications': notifications,
        'banner': banner,
        'toppers': toppers,
        'batches': batches,
        'gallery_items': gallery_items,
        'gallery_categories': gallery_categories,
        'campuses': campuses,
        'page_metas': page_metas,
        'selected_seo_page': selected_seo_page,
        'current_seo_meta': current_seo_meta,
    }
    return render(request, 'website_management.html', context)


def custom_500_handler(request):
    """
    Production-grade 500 error handler.
    Only exposes stack trace & internal hints when DEBUG=True or to authenticated DEVELOPER users.
    """
    import sys
    import traceback
    from django.template import loader
    from django.http import HttpResponseServerError

    exc_type, exc_value, tb = sys.exc_info()
    raw_details = "".join(traceback.format_exception(exc_type, exc_value, tb)) if exc_type else ""
    raw_message = str(exc_value) if exc_value else "An unexpected server error occurred."
    raw_type = exc_type.__name__ if exc_type else "InternalServerError"

    current_user = None
    try:
        current_user = _resolve_current_user(request)
    except Exception:
        current_user = getattr(request, 'current_user', None)

    can_see_debug = bool(settings.DEBUG or (current_user and getattr(current_user, 'is_developer', False)))

    hint = None
    if can_see_debug:
        msg_lower = raw_message.lower()
        if "no such table" in msg_lower or "no such column" in msg_lower or "does not exist" in msg_lower:
            hint = (
                "Database Schema Mismatch: A database table or column is missing. "
                "If you recently restored a backup or updated the software, run 'python manage.py migrate' "
                "in your production server terminal to create missing tables and columns."
            )
        elif "readonly" in msg_lower or "permission" in msg_lower or "disk i/o" in msg_lower:
            hint = (
                "File Permission / Lock Error: Check database and media directory read/write permissions "
                "and restart the production web service."
            )
        elif "database is locked" in msg_lower or "could not connect" in msg_lower:
            hint = (
                "Database Connection / Lock Error: Verify PostgreSQL / database connectivity and worker pool health."
            )
        error_type = raw_type
        error_message = raw_message
        error_details = raw_details
    else:
        error_type = "InternalServerError"
        error_message = "An unexpected server error occurred. Please try again or contact developer support."
        error_details = ""

    fav_url = '/static/images/favicon.png'
    fav_mime = 'image/png'
    try:
        logo_ctx = resolve_master_logo_context(get_cached_settings_dict().get('logo_url', ''))
        fav_url = logo_ctx['software_favicon_url']
        fav_mime = logo_ctx['software_favicon_mime']
    except Exception:
        pass

    context = {
        'error_type': error_type,
        'error_message': error_message,
        'error_details': error_details,
        'error_hint': hint,
        'can_see_debug': can_see_debug,
        'request_path': getattr(request, 'path', ''),
        'software_favicon_url': fav_url,
        'software_favicon_mime': fav_mime,
    }

    try:
        return render(request, '500.html', context, status=500)
    except Exception:
        try:
            t = loader.get_template('500.html')
            return HttpResponseServerError(t.render(context))
        except Exception:
            details_block = f"<pre>{html.escape(error_details)}</pre>" if error_details else ""
            return HttpResponseServerError(
                f"<h1>500 Server Error: {html.escape(error_type)}</h1>"
                f"<p>{html.escape(error_message)}</p>{details_block}"
            )


# -------------------------------------------------------------------
# Student Extra Charges & Charge Categories (Zero-Refresh AJAX APIs)
# -------------------------------------------------------------------

def _get_extra_charge_categories_with_stats():
    """Return active ExtraChargeCategory rows annotated with usage count and total amount."""
    cats = ExtraChargeCategory.objects.filter(is_active=True).annotate(
        charge_count=Count('charges'),
        charge_total=Coalesce(
            Sum('charges__amount'),
            Value(MONEY_ZERO, output_field=DecimalField(max_digits=12, decimal_places=2)),
        ),
    ).order_by('sort_order', 'name')
    return [
        {
            'id': str(c.id),
            'name': c.name,
            'charge_count': int(c.charge_count or 0),
            'charge_total': float(c.charge_total or 0),
        }
        for c in cats
    ]


def _serialize_student_extra_charges(student):
    """Return (charges_list, summary_dict) for a student's extra charges."""
    if not student:
        return [], {'total_amount': 0.0, 'total_paid': 0.0, 'total_pending': 0.0, 'count': 0}

    qs = StudentExtraCharge.objects.filter(student=student).select_related(
        'category', 'admission', 'session', 'branch', 'created_by'
    ).prefetch_related('payment_allocations__payment').order_by('-charge_date', '-created_at')

    charges_list = []
    tot_amt = MONEY_ZERO
    tot_paid = MONEY_ZERO

    for ch in qs:
        amt = ch.amount or MONEY_ZERO
        paid = ch.paid_amount or MONEY_ZERO
        bal = max(MONEY_ZERO, amt - paid)
        tot_amt += amt
        tot_paid += paid
        dt_local = timezone.localtime(ch.charge_date) if ch.charge_date else None
        active_receipts = [
            {
                'id': str(a.payment_id),
                'receipt_number': a.payment.receipt_number,
                'amount': float(a.allocated_amount or MONEY_ZERO),
            }
            for a in ch.payment_allocations.all()
            if a.payment_id and not a.payment.is_reversed
        ]
        charges_list.append({
            'id': str(ch.id),
            'category_id': str(ch.category_id),
            'category_name': ch.category.name if ch.category else '—',
            'admission_id': str(ch.admission_id) if ch.admission_id else '',
            'session_name': ch.session.name if ch.session else (ch.admission.session.name if ch.admission and ch.admission.session else '—'),
            'standard': ch.admission.standard if ch.admission else '',
            'title': ch.title or '',
            'notes': ch.notes or '',
            'amount': float(amt),
            'paid_amount': float(paid),
            'balance_remaining': float(bal),
            'status': ch.status,
            'payment_mode': ch.payment_mode or '',
            'charge_date': dt_local.strftime('%d %b %Y, %I:%M %p') if dt_local else '—',
            'created_by': ch.created_by.name if ch.created_by else 'System',
            'has_active_receipt': bool(active_receipts),
            'receipt_numbers': [r['receipt_number'] for r in active_receipts],
            'receipts': active_receipts,
        })

    tot_pend = max(MONEY_ZERO, tot_amt - tot_paid)
    summary = {
        'total_amount': float(tot_amt),
        'total_paid': float(tot_paid),
        'total_pending': float(tot_pend),
        'count': len(charges_list),
    }
    return charges_list, summary


def _serialize_payment_row_for_profile(payment):
    """Serialize a newly created Payment receipt for instant Receipt History insertion."""
    if not payment:
        return None
    dt_local = timezone.localtime(payment.payment_date) if payment.payment_date else None
    allocs = [
        {'installment_no': a.installment.installment_no, 'label': a.installment.label}
        for a in payment.allocations.select_related('installment').all()
        if a.installment_id
    ]
    ex_allocs = [
        {'label': ea.display_label, 'amount': float(ea.allocated_amount or MONEY_ZERO)}
        for ea in payment.extra_charge_allocations.select_related('extra_charge', 'extra_charge__category').all()
    ]
    return {
        'id': str(payment.id),
        'receipt_number': payment.receipt_number,
        'payment_date_date': dt_local.strftime('%d %b %Y') if dt_local else '—',
        'payment_date_time': dt_local.strftime('%I:%M %p') if dt_local else '',
        'payment_mode': payment.payment_mode,
        'total_amount': float(payment.total_amount or MONEY_ZERO),
        'tuition_amount': float(payment.tuition_amount),
        'extra_charge_amount': float(payment.extra_charge_amount or MONEY_ZERO),
        'reference_number': payment.reference_number or '',
        'notes': payment.notes or '',
        'session_name': payment.session.name if payment.session else '—',
        'standard': payment.admission.standard if payment.admission else '',
        'received_by': payment.received_by.name if payment.received_by else 'System',
        'is_reversed': bool(payment.is_reversed),
        'allocations': allocs,
        'extra_allocations': ex_allocs,
        'modal_url': reverse('payment_receipt_modal', args=[payment.id]),
        'print_url': reverse('payment_receipt_print', args=[payment.id]),
        'void_url': reverse('payment_receipt_void', args=[payment.id]),
    }


def _build_extra_charges_ajax_extras(student, admission_id='', payment=None):
    """Build consolidated profile KPI & session card snapshot for zero-refresh updates."""
    admissions_list = list(
        student.admissions.select_related('branch', 'session', 'fee_plan')
        .prefetch_related('payments', 'fee_plan__installments', 'fee_plan__installments__allocations__payment')
        .order_by('-created_at')
    )
    target_adm = None
    if admission_id:
        target_adm = next((a for a in admissions_list if str(a.id) == str(admission_id)), None)
    if not target_adm:
        target_adm = next((a for a in admissions_list if a.is_active), None) or (admissions_list[0] if admissions_list else None)

    fin = _build_student_profile_financials(student, current_adm=target_adm, admissions_list=admissions_list)
    fs = fin['fee_summary']

    serialized_summary = {}
    for k, v in fs.items():
        serialized_summary[k] = float(v) if isinstance(v, Decimal) else v
    serialized_summary['sessions_count'] = len(admissions_list)

    sessions_payload = [
        {
            'id': str(adm.id),
            'session_name': adm.session.name if adm.session else '—',
            'adm_payable': float(adm.adm_payable),
            'adm_tuition_payable': float(adm.adm_tuition_payable),
            'adm_paid': float(adm.adm_paid),
            'adm_pending': float(adm.adm_pending),
            'adm_extra_total': float(adm.adm_extra_total),
            'adm_extra_paid': float(adm.adm_extra_paid),
            'adm_extra_pending': float(adm.adm_extra_pending),
            'adm_is_cleared': bool(adm.adm_is_cleared),
        }
        for adm in admissions_list
    ]

    payload = {
        'profile_snapshot': {
            'current_admission_id': str(target_adm.id) if target_adm else '',
            'current_session_name': target_adm.session.name if target_adm and target_adm.session else '',
            'fee_summary': serialized_summary,
            'sessions': sessions_payload,
        }
    }
    if payment is not None:
        payload['payment_id'] = str(payment.id)
        payload['receipt_number'] = payment.receipt_number
        payload['payment_row'] = _serialize_payment_row_for_profile(payment)
    return payload


def _create_extra_charge_payment_receipt(
    *,
    student,
    charge,
    pay_amt,
    payment_mode,
    parsed_payment_date,
    reference_number,
    notes,
    current_user,
):
    """Create an official Payment receipt and ExtraChargePaymentAllocation inside an active transaction."""
    pay_adm = charge.admission
    if not pay_adm:
        pay_adm = student.admissions.filter(is_active=True).order_by('-created_at').first() or student.admissions.first()
    pay_branch = charge.branch or (pay_adm.branch if pay_adm else Branch.objects.filter(is_active=True).first())
    pay_session = charge.session or (pay_adm.session if pay_adm else AcademicSession.objects.filter(is_current=True, isActive=True).first())
    if not pay_session:
        pay_session = AcademicSession.objects.first()

    receipt_no = generate_sequential_receipt_number(pay_branch, pay_session)
    payment = Payment.objects.create(
        student=student,
        branch=pay_branch,
        session=pay_session,
        admission=pay_adm,
        receipt_number=receipt_no,
        total_amount=pay_amt,
        extra_charge_amount=pay_amt,
        payment_mode=payment_mode,
        payment_date=parsed_payment_date,
        reference_number=reference_number,
        notes=notes,
        received_by=current_user,
        created_by=current_user,
    )
    ExtraChargePaymentAllocation.objects.create(
        payment=payment,
        extra_charge=charge,
        charge_label=_format_extra_charge_label(charge),
        allocated_amount=pay_amt,
    )
    return payment


def api_manage_extra_charge_categories_view(request):
    """
    AJAX/JSON endpoint for managing Extra Charge Categories without page refresh:
    - GET: list categories with usage stats
    - POST action=add|edit|delete
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Authentication required.'}, status=401)
    if request.method == 'GET':
        if not (
            has_permission(current_user, 'can_view_students')
            or has_permission(current_user, 'can_collect_fees')
            or has_permission(current_user, 'can_edit_students')
        ):
            return JsonResponse({'success': False, 'error': 'Access Denied.'}, status=403)
        return JsonResponse({'success': True, 'categories': _get_extra_charge_categories_with_stats()})

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed.'}, status=405)

    if not (has_permission(current_user, 'can_collect_fees') or has_permission(current_user, 'can_edit_students')):
        return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to manage charge categories.'}, status=403)

    try:
        body = json.loads(request.body.decode('utf-8')) if request.body else {}
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = request.POST

    action = str(body.get('action') or '').strip().lower()

    if action == 'add':
        name = str(body.get('name') or '').strip()[:150]
        if not name:
            return JsonResponse({'success': False, 'error': 'Category name is required.'}, status=400)
        if ExtraChargeCategory.objects.filter(name__iexact=name, is_active=True).exists():
            return JsonResponse({'success': False, 'error': f"Category '{name}' already exists."}, status=400)
        inactive = ExtraChargeCategory.objects.filter(name__iexact=name, is_active=False).first()
        if inactive:
            inactive.name = name
            inactive.is_active = True
            inactive.save()
            cat = inactive
        else:
            cat = ExtraChargeCategory.objects.create(name=name, is_active=True)
        return JsonResponse({
            'success': True,
            'message': f"Category '{cat.name}' created successfully.",
            'category': {'id': str(cat.id), 'name': cat.name, 'charge_count': 0, 'charge_total': 0.0},
            'categories': _get_extra_charge_categories_with_stats(),
        })

    if action == 'edit':
        cat_id = str(body.get('id') or '').strip()
        new_name = str(body.get('name') or '').strip()[:150]
        if not cat_id or not new_name:
            return JsonResponse({'success': False, 'error': 'Category ID and new name are required.'}, status=400)
        cat = ExtraChargeCategory.objects.filter(id=cat_id, is_active=True).first()
        if not cat:
            return JsonResponse({'success': False, 'error': 'Category not found.'}, status=404)
        if ExtraChargeCategory.objects.filter(name__iexact=new_name).exclude(id=cat.id).exists():
            return JsonResponse({'success': False, 'error': f"Category '{new_name}' already exists."}, status=400)
        cat.name = new_name
        cat.save(update_fields=['name', 'updated_at'])
        cnt = cat.charges.count()
        tot = float(cat.charges.aggregate(t=Sum('amount'))['t'] or 0)
        return JsonResponse({
            'success': True,
            'message': f"Category renamed to '{cat.name}' successfully.",
            'category': {'id': str(cat.id), 'name': cat.name, 'charge_count': cnt, 'charge_total': tot},
            'categories': _get_extra_charge_categories_with_stats(),
        })

    if action == 'delete':
        cat_id = str(body.get('id') or '').strip()
        cat = ExtraChargeCategory.objects.filter(id=cat_id, is_active=True).first()
        if not cat:
            return JsonResponse({'success': False, 'error': 'Category not found.'}, status=404)
        cnt = cat.charges.count()
        if cnt > 0:
            tot = float(cat.charges.aggregate(t=Sum('amount'))['t'] or 0)
            return JsonResponse({
                'success': False,
                'protected': True,
                'charge_count': cnt,
                'charge_total': tot,
                'error': f"Category '{cat.name}' has {cnt} recorded charge(s) and is protected from deletion.",
            }, status=400)
        cat_name = cat.name
        cat.delete()
        return JsonResponse({
            'success': True,
            'message': f"Category '{cat_name}' deleted successfully.",
            'categories': _get_extra_charge_categories_with_stats(),
        })

    return JsonResponse({'success': False, 'error': 'Invalid category action.'}, status=400)


def api_student_extra_charges_view(request, student_id):
    """
    AJAX/JSON endpoint for managing Extra Charges on a Student Profile without page refresh.
    """
    current_user = _resolve_current_user(request)
    if not current_user:
        return JsonResponse({'success': False, 'error': 'Authentication required.'}, status=401)

    student = Student.objects.filter(id=student_id).first()
    if not student:
        return JsonResponse({'success': False, 'error': 'Student not found.'}, status=404)
    if not is_user_authorized_for_student(current_user, student):
        return JsonResponse({'success': False, 'error': 'Access Denied outside assigned branch.'}, status=403)

    if request.method == 'GET':
        if not has_permission(current_user, 'can_view_students'):
            return JsonResponse({'success': False, 'error': 'Access Denied.'}, status=403)
        charges_list, summary = _serialize_student_extra_charges(student)
        return JsonResponse({'success': True, 'charges': charges_list, 'summary': summary})

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed.'}, status=405)

    if not (has_permission(current_user, 'can_collect_fees') or has_permission(current_user, 'can_edit_students')):
        return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to manage extra charges.'}, status=403)

    try:
        body = json.loads(request.body.decode('utf-8')) if request.body else {}
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = request.POST

    action = str(body.get('action') or '').strip().lower()
    active_admission_id = str(body.get('active_admission_id') or body.get('admission_id') or '').strip()

    def _parse_optional_payment_datetime(raw_date):
        raw_date = str(raw_date or '').strip()
        if not raw_date:
            return timezone.now()
        date_only = parse_form_date(raw_date)
        now_local = timezone.localtime(timezone.now())
        return date_only.replace(
            hour=now_local.hour,
            minute=now_local.minute,
            second=now_local.second,
            microsecond=now_local.microsecond,
        )

    if action == 'add':
        cat_id = str(body.get('category_id') or '').strip()
        cat = ExtraChargeCategory.objects.filter(id=cat_id, is_active=True).first()
        if not cat:
            return JsonResponse({'success': False, 'error': 'Please select a valid charge category.'}, status=400)
        try:
            amount = parse_non_negative_money(body.get('amount'), allow_blank=False)
            if amount <= MONEY_ZERO:
                return JsonResponse({'success': False, 'error': 'Charge amount must be greater than zero.'}, status=400)
            paid_amount = parse_non_negative_money(body.get('paid_amount', 0), allow_blank=True)
        except ValueError as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=400)

        if paid_amount > amount:
            return JsonResponse({'success': False, 'error': 'Paid amount cannot exceed charge amount.'}, status=400)
        if paid_amount > MONEY_ZERO and not has_permission(current_user, 'can_collect_fees'):
            return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to collect fees.'}, status=403)

        admission_id = str(body.get('admission_id') or '').strip()
        if admission_id == 'UNASSIGNED':
            adm = None
        elif admission_id:
            adm = student.admissions.select_related('branch', 'session').filter(id=admission_id).first()
            if not adm:
                return JsonResponse({'success': False, 'error': 'Selected academic session enrollment not found.'}, status=404)
        else:
            adm_base = student.admissions.select_related('branch', 'session')
            if _is_branch_restricted(current_user):
                adm_base = adm_base.filter(branch_id=current_user.branch_id) if current_user.branch_id else student.admissions.none()
            adm = adm_base.filter(is_active=True).order_by('-created_at').first() or adm_base.order_by('-created_at').first()

        if adm and not is_user_authorized_for_branch(current_user, adm.branch_id):
            return JsonResponse({'success': False, 'error': 'Access Denied: You cannot add extra charges outside your assigned branch.'}, status=403)

        if adm and adm.branch:
            branch_obj = adm.branch
        elif _is_branch_restricted(current_user):
            branch_obj = Branch.objects.filter(id=current_user.branch_id, is_active=True).first() if current_user.branch_id else None
        else:
            scoped_b_id = request.session.get('selected_branch_id')
            branch_obj = (
                (Branch.objects.filter(id=scoped_b_id, is_active=True).first() if scoped_b_id and scoped_b_id != 'ALL' else None)
                or (Branch.objects.filter(id=current_user.branch_id, is_active=True).first() if getattr(current_user, 'branch_id', None) else None)
                or Branch.objects.filter(is_active=True).first()
            )
        if not branch_obj or not is_user_authorized_for_branch(current_user, branch_obj.id):
            return JsonResponse({'success': False, 'error': 'No authorized active branch found for extra charge.'}, status=403 if branch_obj else 400)

        payment_mode = str(body.get('payment_mode') or '').strip().upper()
        if payment_mode and payment_mode not in VALID_PAYMENT_MODES:
            payment_mode = 'CASH'
        if paid_amount > MONEY_ZERO and not payment_mode:
            payment_mode = 'CASH'

        reference_number = (str(body.get('reference_number') or '').strip()[:100]) or None
        charge_notes = str(body.get('notes') or '').strip() or None
        payment_notes = str(body.get('payment_notes') or '').strip() or charge_notes

        try:
            parsed_payment_date = _parse_optional_payment_datetime(body.get('payment_date'))
        except ValueError as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=400)

        created_payment = None
        with transaction.atomic():
            charge = StudentExtraCharge(
                student=student,
                admission=adm,
                branch=branch_obj,
                session=adm.session if adm else None,
                category=cat,
                title=str(body.get('title') or '').strip()[:200] or None,
                amount=amount,
                paid_amount=paid_amount,
                payment_mode=payment_mode if paid_amount > MONEY_ZERO else (payment_mode or None),
                charge_date=timezone.now(),
                notes=charge_notes,
                created_by=current_user,
            )
            charge.sync_status()
            charge.save()

            if paid_amount > MONEY_ZERO:
                created_payment = _create_extra_charge_payment_receipt(
                    student=student,
                    charge=charge,
                    pay_amt=paid_amount,
                    payment_mode=payment_mode,
                    parsed_payment_date=parsed_payment_date,
                    reference_number=reference_number,
                    notes=payment_notes,
                    current_user=current_user,
                )

        invalidate_financial_cache()
        invalidate_student_cache(student.id)

        charges_list, summary = _serialize_student_extra_charges(student)
        extras = _build_extra_charges_ajax_extras(student, admission_id=active_admission_id, payment=created_payment)
        msg = f"Extra charge '{cat.name}' (₹{amount:,.0f}) added successfully."
        if created_payment:
            msg = f"Extra charge '{cat.name}' (₹{amount:,.0f}) added and Receipt #{created_payment.receipt_number} generated for ₹{paid_amount:,.0f}."
        return JsonResponse({
            'success': True,
            'message': msg,
            'charges': charges_list,
            'summary': summary,
            'categories': _get_extra_charge_categories_with_stats(),
            **extras,
        })

    if action in ('pay', 'mark_paid'):
        if not has_permission(current_user, 'can_collect_fees'):
            return JsonResponse({'success': False, 'error': 'Access Denied: You do not have permission to collect fees.'}, status=403)
        charge_id = str(body.get('charge_id') or '').strip()
        payment_mode = str(body.get('payment_mode') or 'CASH').strip().upper()
        if payment_mode not in VALID_PAYMENT_MODES:
            payment_mode = 'CASH'
        reference_number = (str(body.get('reference_number') or '').strip()[:100]) or None
        pay_notes = str(body.get('notes') or '').strip() or None
        try:
            parsed_payment_date = _parse_optional_payment_datetime(body.get('payment_date'))
        except ValueError as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=400)

        with transaction.atomic():
            charge = StudentExtraCharge.objects.select_for_update().select_related(
                'category', 'admission', 'session', 'branch'
            ).filter(id=charge_id, student=student).first()
            if not charge:
                return JsonResponse({'success': False, 'error': 'Extra charge record not found.'}, status=404)
            if not is_user_authorized_for_branch(current_user, charge.branch_id):
                return JsonResponse({'success': False, 'error': 'Access Denied: You cannot collect extra charges outside your assigned branch.'}, status=403)
            remaining = charge.balance_remaining
            if remaining <= MONEY_ZERO:
                return JsonResponse({'success': False, 'error': 'This extra charge is already fully paid.'}, status=400)
            raw_pay = body.get('pay_amount')
            if raw_pay in (None, ''):
                pay_amt = remaining
            else:
                try:
                    pay_amt = parse_non_negative_money(raw_pay, allow_blank=False)
                except ValueError as exc:
                    return JsonResponse({'success': False, 'error': str(exc)}, status=400)
                if pay_amt <= MONEY_ZERO or pay_amt > remaining:
                    return JsonResponse({'success': False, 'error': f"Payment must be between ₹1 and ₹{remaining:,.0f}."}, status=400)

            created_payment = _create_extra_charge_payment_receipt(
                student=student,
                charge=charge,
                pay_amt=pay_amt,
                payment_mode=payment_mode,
                parsed_payment_date=parsed_payment_date,
                reference_number=reference_number,
                notes=pay_notes,
                current_user=current_user,
            )
            charge.paid_amount = (charge.paid_amount or MONEY_ZERO) + pay_amt
            charge.payment_mode = payment_mode
            charge.sync_status()
            charge.save()

        invalidate_financial_cache()
        invalidate_student_cache(student.id)

        charges_list, summary = _serialize_student_extra_charges(student)
        extras = _build_extra_charges_ajax_extras(student, admission_id=active_admission_id, payment=created_payment)
        return JsonResponse({
            'success': True,
            'message': f"Payment of ₹{pay_amt:,.0f} recorded on '{charge.category.name}' (Receipt #{created_payment.receipt_number}).",
            'charges': charges_list,
            'summary': summary,
            **extras,
        })

    if action == 'edit':
        charge_id = str(body.get('charge_id') or '').strip()
        cat_id = str(body.get('category_id') or '').strip()
        with transaction.atomic():
            charge = StudentExtraCharge.objects.select_for_update().filter(id=charge_id, student=student).first()
            if not charge:
                return JsonResponse({'success': False, 'error': 'Extra charge record not found.'}, status=404)
            if not is_user_authorized_for_branch(current_user, charge.branch_id):
                return JsonResponse({'success': False, 'error': 'Access Denied: You cannot modify extra charges outside your assigned branch.'}, status=403)
            if cat_id:
                cat = ExtraChargeCategory.objects.filter(id=cat_id, is_active=True).first()
                if not cat:
                    return JsonResponse({'success': False, 'error': 'Selected category not found.'}, status=400)
                charge.category = cat
            if 'admission_id' in body:
                new_adm_id = str(body.get('admission_id') or '').strip()
                if new_adm_id == 'UNASSIGNED':
                    new_adm_id = ''
                curr_adm_id = str(charge.admission_id or '')
                if new_adm_id != curr_adm_id:
                    has_active_rcpt = charge.payment_allocations.filter(payment__is_reversed=False).exists()
                    if has_active_rcpt:
                        return JsonResponse({
                            'success': False,
                            'error': 'Cannot reassign session for an extra charge with active payment receipts. Void receipt(s) first.'
                        }, status=400)
                    if new_adm_id:
                        new_adm = student.admissions.select_related('session', 'branch').filter(id=new_adm_id).first()
                        if not new_adm:
                            return JsonResponse({'success': False, 'error': 'Selected academic session enrollment not found.'}, status=400)
                        if not is_user_authorized_for_branch(current_user, new_adm.branch_id):
                            return JsonResponse({'success': False, 'error': 'Access Denied: You cannot move an extra charge to an enrollment outside your assigned branch.'}, status=403)
                        charge.admission = new_adm
                        charge.session = new_adm.session
                        charge.branch = new_adm.branch
                    else:
                        charge.admission = None
                        charge.session = None
            if 'amount' in body:
                try:
                    new_amt = parse_non_negative_money(body.get('amount'), allow_blank=False)
                except ValueError as exc:
                    return JsonResponse({'success': False, 'error': str(exc)}, status=400)
                if new_amt <= MONEY_ZERO:
                    return JsonResponse({'success': False, 'error': 'Amount must be greater than zero.'}, status=400)
                if new_amt < (charge.paid_amount or MONEY_ZERO):
                    return JsonResponse({'success': False, 'error': f"Amount cannot be less than already paid (₹{charge.paid_amount:,.0f})."}, status=400)
                charge.amount = new_amt
            if 'title' in body:
                charge.title = str(body.get('title') or '').strip()[:200] or None
            if 'notes' in body:
                charge.notes = str(body.get('notes') or '').strip() or None
            charge.sync_status()
            charge.save()

        invalidate_financial_cache()
        invalidate_student_cache(student.id)

        charges_list, summary = _serialize_student_extra_charges(student)
        extras = _build_extra_charges_ajax_extras(student, admission_id=active_admission_id)
        return JsonResponse({
            'success': True,
            'message': 'Extra charge updated successfully.',
            'charges': charges_list,
            'summary': summary,
            'categories': _get_extra_charge_categories_with_stats(),
            **extras,
        })

    if action == 'delete':
        charge_id = str(body.get('charge_id') or '').strip()
        with transaction.atomic():
            charge = StudentExtraCharge.objects.select_for_update().filter(id=charge_id, student=student).first()
            if not charge:
                return JsonResponse({'success': False, 'error': 'Extra charge record not found.'}, status=404)
            if not is_user_authorized_for_branch(current_user, charge.branch_id):
                return JsonResponse({'success': False, 'error': 'Access Denied: You cannot delete extra charges outside your assigned branch.'}, status=403)
            if not is_user_authorized_for_branch(current_user, charge.branch_id):
                return JsonResponse({'success': False, 'error': 'Access Denied: You cannot delete extra charges outside your assigned branch.'}, status=403)
            if not is_user_authorized_for_branch(current_user, charge.branch_id):
                return JsonResponse({'success': False, 'error': 'Access Denied: You cannot delete extra charges outside your assigned branch.'}, status=403)
            cat_name = charge.category.name if charge.category else 'Charge'
            active_allocs = list(
                charge.payment_allocations.select_related('payment').filter(payment__is_reversed=False)
            )
            if active_allocs:
                receipt_list = ', '.join(f"#{a.payment.receipt_number}" for a in active_allocs)
                return JsonResponse({
                    'success': False,
                    'protected': True,
                    'error': f"Financial Protection Guard: Cannot delete '{cat_name}' because it has active payment receipt(s) ({receipt_list}). Refund/void the receipt(s) first.",
                }, status=400)
            charge.delete()

        invalidate_financial_cache()
        invalidate_student_cache(student.id)

        charges_list, summary = _serialize_student_extra_charges(student)
        extras = _build_extra_charges_ajax_extras(student, admission_id=active_admission_id)
        return JsonResponse({
            'success': True,
            'message': f"Extra charge '{cat_name}' removed.",
            'charges': charges_list,
            'summary': summary,
            'categories': _get_extra_charge_categories_with_stats(),
            **extras,
        })

    return JsonResponse({'success': False, 'error': 'Invalid extra charge action.'}, status=400)





