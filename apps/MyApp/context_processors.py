import hashlib
import os
from django.conf import settings as django_settings
from .models import Branch, AcademicSession, SystemSetting, User, WebsiteCampus
from .auth_utils import get_user_permissions
from .cache_utils import (
    safe_cache_get,
    safe_cache_set,
    safe_cache_delete,
    build_cache_key,
    invalidate_context_cache,
    TTL_CONTEXT,
)


def normalize_media_url(raw_url):
    """Normalizes legacy /api/uploads/ media paths to canonical /media/ paths."""
    val = str(raw_url or '').strip()
    if val.startswith('/api/uploads/'):
        val = val.replace('/api/uploads/', '/media/', 1)
    return val


def resolve_media_disk_path(raw_url):
    """Safely resolves a /media/... URL inside MEDIA_ROOT and returns its path if it exists on disk."""
    clean = normalize_media_url(raw_url)
    if not clean.startswith('/media/'):
        return None
    rel_p = clean[len('/media/'):].lstrip('/\\')
    if not rel_p or '..' in rel_p.replace('\\', '/').split('/'):
        return None
    media_root_real = os.path.realpath(str(django_settings.MEDIA_ROOT))
    candidate_real = os.path.realpath(os.path.join(media_root_real, rel_p.replace('/', os.sep)))
    try:
        if os.path.commonpath([media_root_real, candidate_real]) != media_root_real or candidate_real == media_root_real:
            return None
    except ValueError:
        return None
    if os.path.isfile(candidate_real):
        return candidate_real
    return None


def get_logo_mime_type(path_or_url):
    """Returns appropriate image MIME type for <link rel='icon'> and HTTP responses."""
    ext = os.path.splitext(str(path_or_url or '').split('?', 1)[0])[1].lower()
    if ext in ('.jpg', '.jpeg'):
        return 'image/jpeg'
    if ext == '.webp':
        return 'image/webp'
    return 'image/png'


def _cached_media_exists(clean_media_url):
    """Checks whether a /media/... file exists under current MEDIA_ROOT using context-versioned cache."""
    media_root_real = os.path.realpath(str(django_settings.MEDIA_ROOT))
    digest = hashlib.md5(f"{media_root_real}:{clean_media_url}".encode('utf-8')).hexdigest()[:16]
    cache_key = build_cache_key('context', f"media_exists_{digest}")
    exists = safe_cache_get(cache_key)
    if exists is None:
        exists = bool(resolve_media_disk_path(clean_media_url))
        safe_cache_set(cache_key, exists, 600)
    return bool(exists)


def resolve_master_logo_context(raw_logo_url):
    """
    Resolves the central Settings official logo for software branding, sidebar, login, public portal, and favicon.
    Deliberately independent of branch billing logos, and routes custom uploads through /institute-logo/
    so Django serves directly from MEDIA_ROOT even if reverse-proxy /media/ paths differ.
    """
    normalized = normalize_media_url(raw_logo_url)
    if normalized.startswith('/media/'):
        if _cached_media_exists(normalized):
            ver = hashlib.md5(normalized.encode('utf-8')).hexdigest()[:12]
            return {
                'raw_url': normalized,
                'exists_on_disk': True,
                'is_missing': False,
                'logo_version': ver,
                'software_logo_url': f"/institute-logo/?v={ver}",
                'software_favicon_url': f"/institute-logo/?kind=favicon&v={ver}",
                'software_favicon_mime': get_logo_mime_type(normalized),
            }
        return {
            'raw_url': normalized,
            'exists_on_disk': False,
            'is_missing': True,
            'logo_version': '',
            'software_logo_url': '/static/images/logo-master.png',
            'software_favicon_url': '/static/images/favicon.png',
            'software_favicon_mime': 'image/png',
        }
    if normalized.startswith('/static/'):
        ver = hashlib.md5(normalized.encode('utf-8')).hexdigest()[:12]
        return {
            'raw_url': normalized,
            'exists_on_disk': True,
            'is_missing': False,
            'logo_version': ver,
            'software_logo_url': normalized,
            'software_favicon_url': normalized,
            'software_favicon_mime': get_logo_mime_type(normalized),
        }
    return {
        'raw_url': '',
        'exists_on_disk': False,
        'is_missing': False,
        'logo_version': '',
        'software_logo_url': '/static/images/logo-master.png',
        'software_favicon_url': '/static/images/favicon.png',
        'software_favicon_mime': 'image/png',
    }


def get_cached_website_campuses():
    """Returns active website campuses cached with automated signal-based invalidation."""
    cache_key = build_cache_key('context', 'website_campuses')
    campuses = safe_cache_get(cache_key)
    if campuses is None:
        try:
            campuses = list(WebsiteCampus.objects.filter(is_active=True).order_by('sort_order', 'name'))
            safe_cache_set(cache_key, campuses, TTL_CONTEXT)
        except Exception:
            campuses = []
    return campuses


def get_cached_website_batches():
    """Returns active website batches cached with automated invalidation."""
    cache_key = build_cache_key('context', 'website_batches')
    batches = safe_cache_get(cache_key)
    if batches is None:
        try:
            from .models import WebsiteBatchCard
            batches = list(WebsiteBatchCard.objects.filter(is_active=True).order_by('sort_order', 'id'))
            safe_cache_set(cache_key, batches, TTL_CONTEXT)
        except Exception:
            batches = []
    return batches


def get_cached_website_banner():
    """Returns the active website announcement banner cached with automated invalidation."""
    cache_key = build_cache_key('context', 'website_banner')
    banner = safe_cache_get(cache_key)
    if banner is None:
        try:
            from .models import WebsiteBanner
            banner = WebsiteBanner.objects.filter(is_active=True).first()
            safe_cache_set(cache_key, banner, TTL_CONTEXT)
        except Exception:
            banner = None
    return banner


def get_cached_branches():
    """Returns active branches cached with automated signal-based invalidation."""
    cache_key = build_cache_key('context', 'active_branches')
    branches = safe_cache_get(cache_key)
    if branches is None:
        try:
            branches = list(Branch.objects.filter(is_active=True).order_by('name'))
            safe_cache_set(cache_key, branches, TTL_CONTEXT)
        except Exception:
            branches = []
    return branches


def get_cached_sessions():
    """Returns active academic sessions cached with automated signal-based invalidation."""
    cache_key = build_cache_key('context', 'active_sessions')
    sessions = safe_cache_get(cache_key)
    if sessions is None:
        try:
            sessions = list(AcademicSession.objects.filter(isActive=True).order_by('-start_date'))
            safe_cache_set(cache_key, sessions, TTL_CONTEXT)
        except Exception:
            sessions = []
    return sessions


SENSITIVE_SETTING_KEYS = {
    'whatsapp_meta_access_token',
    'whatsapp_meta_webhook_token',
    'whatsapp_meta_app_secret',
    'whatsapp_bridge_token',
    'license_is_active',
    'license_expiry_date',
}


def sanitize_settings_for_context(settings_dict: dict) -> dict:
    """Returns a copy of settings with private tokens and developer OTP keys stripped."""
    if not isinstance(settings_dict, dict):
        return {}
    clean = {}
    for k, v in settings_dict.items():
        key_str = str(k)
        if key_str.startswith('dev_otp_') or key_str in SENSITIVE_SETTING_KEYS:
            continue
        clean[k] = v
    clean['whatsapp_meta_access_token_configured'] = bool((settings_dict.get('whatsapp_meta_access_token') or '').strip())
    clean['whatsapp_meta_webhook_token_configured'] = bool((settings_dict.get('whatsapp_meta_webhook_token') or '').strip())
    return clean


def get_cached_settings_dict():
    """Returns system settings dictionary cached with automated signal-based invalidation."""
    cache_key = build_cache_key('context', 'system_settings_dict')
    s_dict = safe_cache_get(cache_key)
    if s_dict is None:
        try:
            settings_qs = SystemSetting.objects.exclude(key__startswith='dev_otp_')
            s_dict = {s.key: s.value for s in settings_qs}
            safe_cache_set(cache_key, s_dict, TTL_CONTEXT)
        except Exception:
            s_dict = {}
    return s_dict


def get_branch_branding(branch=None):
    """
    Returns dedicated branding dict for a given branch with graceful fallback to central institute settings.
    Used across headers, fee receipts, and WhatsApp dispatches.
    """
    settings = get_cached_settings_dict()
    master_name = settings.get('institute_name', 'Sutawane Classes')
    master_logo_ctx = resolve_master_logo_context(settings.get('logo_url'))
    master_logo = normalize_media_url(settings.get('logo_url')) or '/static/images/logo-master.png'
    master_address = settings.get('address', '')
    master_phone = settings.get('phone', '')
    master_email = settings.get('email', '')
    master_tagline = settings.get('tagline', '')
    if branch:
        b_class_name = getattr(branch, 'class_name', None) or master_name
        branch_raw_logo = normalize_media_url(branch.logo_url)
        b_logo = branch_raw_logo or master_logo
        if branch_raw_logo and branch_raw_logo.startswith('/media/') and _cached_media_exists(branch_raw_logo):
            b_ver = hashlib.md5(branch_raw_logo.encode('utf-8')).hexdigest()[:12]
            b_display_logo = f"/branch-logo/{branch.id}/?v={b_ver}"
        elif branch_raw_logo and branch_raw_logo.startswith('/static/'):
            b_display_logo = branch_raw_logo
        else:
            b_display_logo = master_logo_ctx['software_logo_url']
        b_address = branch.address or master_address
        b_phone = branch.phone or master_phone
        b_email = getattr(branch, 'email', None) or master_email
        b_tagline = getattr(branch, 'tagline', None) or master_tagline
        return {
            'class_name': b_class_name,
            'branch_name': branch.name,
            'code': branch.code,
            'address': b_address,
            'phone': b_phone,
            'email': b_email,
            'tagline': b_tagline,
            'logo_url': b_logo,
            'display_logo_url': b_display_logo,
            'is_branch_specific': bool(getattr(branch, 'class_name', None) or branch.logo_url),
        }
    return {
        'class_name': master_name,
        'branch_name': 'Central Campus',
        'code': 'MAIN',
        'address': master_address,
        'phone': master_phone,
        'email': master_email,
        'tagline': master_tagline,
        'logo_url': master_logo,
        'display_logo_url': master_logo_ctx['software_logo_url'],
        'is_branch_specific': False,
    }


def invalidate_global_context_cache():
    """Immediately clears caches for branches, sessions, system settings, website campuses, website batches, and website banner."""
    invalidate_context_cache()
    safe_cache_delete(build_cache_key('context', 'website_campuses'))
    safe_cache_delete(build_cache_key('context', 'website_batches'))
    safe_cache_delete(build_cache_key('context', 'website_banner'))



def global_context(request):
    """
    High-Performance Global Context Processor for Sutawane Classes Management Software.
    Provides session-persistent branch, session, institute branding, and user state
    using memory caching to eliminate duplicate database and disk operations.
    Fully fail-safe: will never crash the request or error template rendering.
    """
    try:
        session = getattr(request, 'session', None)
        if session is None:
            session = {}

        # 0. User Session & Permissions Context (NEVER fall back to CLASS_OWNER for anonymous/inactive sessions)
        current_user = getattr(request, 'current_user', None)
        if not current_user and session:
            try:
                user_id = session.get('user_id')
                if user_id:
                    current_user = User.objects.filter(id=user_id, is_active=True).first()
            except Exception:
                current_user = None

        is_developer = current_user.role == 'DEVELOPER' if current_user else False
        is_class_owner = current_user.role == 'CLASS_OWNER' if current_user else False
        is_branch_manager = current_user.role == 'BRANCH_MANAGER' if current_user else False
        user_permissions = get_user_permissions(current_user)

        # 1. Active Branches & Selected Branch (In-Memory Cached)
        branches = get_cached_branches()
        selected_branch_id = session.get('selected_branch_id', 'ALL') if session else 'ALL'

        # Strict branch restriction for Branch Managers
        if is_branch_manager and current_user and user_permissions.get('restricted_to_assigned_branch', True):
            if current_user.branch_id:
                selected_branch = next((b for b in branches if str(b.id) == str(current_user.branch_id)), None)
                if selected_branch:
                    selected_branch_id = str(selected_branch.id)
                else:
                    selected_branch_id = 'ALL'
            else:
                selected_branch = None
                selected_branch_id = 'ALL'
        else:
            selected_branch = None
            if selected_branch_id and selected_branch_id != 'ALL':
                selected_branch = next((b for b in branches if str(b.id) == str(selected_branch_id)), None)
                if not selected_branch:
                    selected_branch_id = 'ALL'
                    if current_user and session:
                        try:
                            session['selected_branch_id'] = 'ALL'
                        except Exception:
                            pass

        # 2. Active Academic Sessions & Selected Session (In-Memory Cached)
        sessions = get_cached_sessions()
        selected_session_id = session.get('selected_session_id') if session else None

        if not selected_session_id:
            current_sess = next((s for s in sessions if s.is_current), None)
            if current_sess:
                selected_session_id = str(current_sess.id)
            elif sessions:
                selected_session_id = str(sessions[0].id)
            else:
                selected_session_id = 'ALL'
            if current_user and session:
                try:
                    session['selected_session_id'] = selected_session_id
                except Exception:
                    pass

        selected_session = None
        if selected_session_id and selected_session_id != 'ALL':
            selected_session = next((s for s in sessions if str(s.id) == str(selected_session_id)), None)
            if not selected_session:
                current_sess = next((s for s in sessions if s.is_current), None)
                if current_sess:
                    selected_session_id = str(current_sess.id)
                    selected_session = current_sess
                else:
                    selected_session_id = 'ALL'
                if current_user and session:
                    try:
                        session['selected_session_id'] = selected_session_id
                    except Exception:
                        pass

        # 3. System Branding & Settings (Keep Branch Billing Separate from Software UI Branding)
        raw_settings_dict = get_cached_settings_dict()
        settings_dict = sanitize_settings_for_context(raw_settings_dict)
        branch_branding = get_branch_branding(selected_branch)
        institute_name = branch_branding['class_name']

        # Software Logo & Icon ALWAYS follow central Settings Official Logo (never overridden by branch billing logo)
        master_logo_ctx = resolve_master_logo_context(settings_dict.get('logo_url'))
        active_logo_url = master_logo_ctx['software_logo_url']
        software_favicon_url = master_logo_ctx['software_favicon_url']
        software_favicon_mime = master_logo_ctx['software_favicon_mime']
        has_custom_software_logo = master_logo_ctx['exists_on_disk']

        # 4. UI Preferences
        is_sidebar_collapsed = bool(session.get('is_sidebar_collapsed', False))

        # 5. WhatsApp Configuration & Visibility Controls
        whatsapp_enabled = settings_dict.get('whatsapp_enabled', 'true') != 'false'
        whatsapp_mode = settings_dict.get('whatsapp_mode', 'both')  # 'automatic' | 'manual' | 'both' | 'off'
        whatsapp_show_manual_buttons = whatsapp_enabled and (whatsapp_mode in ('manual', 'both'))
        whatsapp_auto_enabled = whatsapp_enabled and (whatsapp_mode in ('automatic', 'both'))

        return {
            'branches': branches,
            'sessions': sessions,
            'selected_branch_id': selected_branch_id,
            'selected_branch': selected_branch,
            'selected_session_id': selected_session_id,
            'selected_session': selected_session,
            'institute_settings': settings_dict,
            'active_branch_branding': branch_branding,
            'institute_name': institute_name,
            'active_logo_url': active_logo_url,
            'software_logo_url': active_logo_url,
            'software_favicon_url': software_favicon_url,
            'software_favicon_mime': software_favicon_mime,
            'has_custom_software_logo': has_custom_software_logo,
            'current_user': current_user,
            'is_developer': is_developer,
            'is_class_owner': is_class_owner,
            'is_branch_manager': is_branch_manager,
            'assigned_branch': selected_branch if (current_user and is_branch_manager) else None,
            'user_permissions': user_permissions,
            'is_sidebar_collapsed': is_sidebar_collapsed,
            'whatsapp_enabled': whatsapp_enabled,
            'whatsapp_mode': whatsapp_mode,
            'whatsapp_show_manual_buttons': whatsapp_show_manual_buttons,
            'whatsapp_auto_enabled': whatsapp_auto_enabled,
            'website_campuses': get_cached_website_campuses(),
            'website_batches': get_cached_website_batches(),
            'website_banner': get_cached_website_banner(),
            'is_user_authenticated': bool(current_user),
        }
    except Exception:
        # Failsafe fallback context so template rendering never breaks
        return {
            'branches': [],
            'sessions': [],
            'selected_branch_id': 'ALL',
            'selected_branch': None,
            'selected_session_id': 'ALL',
            'selected_session': None,
            'institute_settings': {},
            'active_branch_branding': {
                'class_name': 'Sutawane Classes',
                'branch_name': 'Central Campus',
                'code': 'MAIN',
                'address': '',
                'phone': '',
                'email': '',
                'tagline': '',
                'logo_url': '/static/images/logo-master.png',
                'is_branch_specific': False,
            },
            'institute_name': 'Sutawane Classes',
            'active_logo_url': '/static/images/logo-master.png',
            'software_logo_url': '/static/images/logo-master.png',
            'software_favicon_url': '/static/images/favicon.png',
            'software_favicon_mime': 'image/png',
            'has_custom_software_logo': False,
            'current_user': None,
            'is_developer': False,
            'is_class_owner': False,
            'is_branch_manager': False,
            'assigned_branch': None,
            'user_permissions': {},
            'is_sidebar_collapsed': False,
            'whatsapp_enabled': False,
            'whatsapp_mode': 'off',
            'whatsapp_show_manual_buttons': False,
            'whatsapp_auto_enabled': False,
            'website_campuses': [],
            'website_batches': [],
            'website_banner': None,
            'is_user_authenticated': False,
        }

