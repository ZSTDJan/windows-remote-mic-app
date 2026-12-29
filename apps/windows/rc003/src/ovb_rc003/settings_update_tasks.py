"""Update work that runs outside Qt. Only the controller publishes UI state."""
from pathlib import Path

from . import application_update


def check(*, session, cache, silent, version):
    """Return the result and whether the same check should refresh voice catalogs."""
    check_catalog = False
    try:
        check_catalog = not silent or application_update.claim_daily_update_check(
            session.root if session else cache
        )
        if session:
            result = session.check(check_catalog)
            if session.last_check_rate_limited:
                check_catalog = False
        else:
            result = application_update.check_for_update(version) if check_catalog else None
        return (True, result), check_catalog
    except application_update.ApplicationUpdateError as exc:
        return (False, exc), check_catalog and exc.code != "rate_limited"
    except Exception:
        error = application_update.ApplicationUpdateError("unexpected", "检查更新失败，请稍后重试。")
        return (False, error), check_catalog


def download(*, session, cache, release, package_kind, desktop, cancel_event, progress):
    try:
        if session:
            return True, session.download(release, cancel_event, progress)
        application_update.cleanup_obsolete_update_downloads(cache, release.version, include_current=False)
        result = application_update.download_update_package(
            release, package_kind, cache / release.version.text,
            cancel_event=cancel_event, progress_callback=progress,
        )
        if not desktop:
            raise application_update.ApplicationUpdateError(
                "desktop_unavailable", "无法找到桌面，更新包保留在下载缓存中，请稍后重试。"
            )
        return True, application_update.save_update_to_desktop(result, Path(desktop), cancel_event=cancel_event)
    except (application_update.ApplicationUpdateCancelled, application_update.ApplicationUpdateError) as exc:
        return False, exc
    except Exception:
        return False, application_update.ApplicationUpdateError("unexpected", "下载更新包失败，请稍后重试。")
