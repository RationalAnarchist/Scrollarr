import json
import logging
import threading
import time
import os
from datetime import datetime, timedelta, timezone
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func
from .database import SessionLocal, Story, Chapter, DownloadHistory, Source, init_db
from .story_manager import StoryManager, get_story_polling_policy, _to_naive_utc
from .notifications import NotificationManager
from .config import config_manager
from .library_manager import LibraryManager
from .polite_requester import PoliteRequester
from .rate_limiter import (
    rate_limiter,
    RateLimitError,
    DuplicateQueueItemError,
    resolve_source_key,
)

# Configure logging
logger = logging.getLogger(__name__)

class JobManager:
    def __init__(self):
        self.scheduler = BackgroundScheduler()
        self.story_manager = StoryManager()
        self.notification_manager = NotificationManager()
        self.library_manager = LibraryManager()
        self.running = False
        self.task_status = {} # {task_id: {last_run, duration, status, next_run}}
        self._is_checking_updates = False
        self._downloaded_chapters_batch = {} # {story_id: [chapter_info, ...]} persisted across batched download cycles
        self._pending_adds_lock = threading.Lock()
        self._pending_story_adds = {} # {canonical_url: {url, profile_id, provider_key, source_key, status, queued_at, story_id, error}}

    def _track_job(self, job_name, func):
        """
        Wrapper to track job execution status and log to DB.
        """
        def wrapper():
            start_time = time.time()
            status = "Success"
            error_details = None

            try:
                # Log start
                logger.info(f"Starting job: {job_name}")
                func()
            except Exception as e:
                status = "Failed"
                error_details = str(e)
                logger.error(f"Job {job_name} failed: {e}")
            finally:
                end_time = time.time()
                duration = end_time - start_time

                # Update in-memory status
                self.task_status[job_name] = {
                    "last_run": datetime.now().isoformat(),
                    "duration": f"{duration:.2f}s",
                    "status": status,
                    "next_run": self._get_next_run_time(job_name)
                }

                # Log to DB
                session = SessionLocal()
                try:
                    history = DownloadHistory(
                        event_type='system',
                        status=status,
                        details=f"Task: {job_name}. {error_details if error_details else ''}"
                    )
                    session.add(history)
                    session.commit()
                except Exception as e:
                    logger.error(f"Failed to log task history: {e}")
                finally:
                    session.close()

        return wrapper

    def _get_next_run_time(self, job_id):
        job = self.scheduler.get_job(job_id)
        if job and job.next_run_time:
             return job.next_run_time.isoformat()
        return None

    def get_tasks(self):
        """Returns the current status of all tracked tasks."""
        tasks = []
        # Defined tasks and their readable names
        defined_tasks = {
            'check_updates': {'name': 'Check for Updates', 'interval': f"{config_manager.get('update_interval_hours', 1)} hours"},
            'download_queue': {'name': 'Process Download Queue', 'interval': f"{config_manager.get('worker_sleep_min', 30.0)} seconds"},
            'check_metadata': {'name': 'Check Missing Metadata', 'interval': '12 hours'},
            'queue_health_check': {'name': 'Daily Queue Health Check', 'interval': '24 hours'},
            'database_backup': {'name': 'Database Backup', 'interval': '1 week'}
        }

        for task_id, info in defined_tasks.items():
            status = self.task_status.get(task_id, {})
            # Get next run time from scheduler if not in status (e.g. before first run)
            next_run = status.get('next_run') or self._get_next_run_time(task_id)

            tasks.append({
                "id": task_id,
                "name": info['name'],
                "interval": info['interval'],
                "last_run": status.get("last_run", "Never"),
                "duration": status.get("duration", "0s"),
                "status": status.get("status", "Pending"),
                "next_run": next_run
            })
        return tasks

    def trigger_task(self, task_id):
        """Manually triggers a task."""
        job = self.scheduler.get_job(task_id)
        if job:
            job.modify(next_run_time=datetime.now())
            return True
        return False

    def start(self):
        """Starts the scheduler with configured jobs."""
        init_db()
        self.running = True
        self.update_jobs()
        self.scheduler.start()

        # Delay startup background jobs so restarting the server/pod gives the user
        # a clean window to look up or add stories without competing against startup bursts.
        self.scheduler.add_job(
            self._track_job('check_metadata', self.check_missing_metadata),
            'date',
            run_date=datetime.now() + timedelta(seconds=120),
            id='check_metadata_startup'
        )

        self.scheduler.add_job(
            self._track_job('check_updates', self.check_for_updates),
            'date',
            run_date=datetime.now() + timedelta(seconds=180),
            id='check_updates_startup'
        )

        logger.info("JobManager started.")

    def stop(self):
        """Stops the scheduler."""
        self.running = False
        if self.scheduler.running:
            self.scheduler.shutdown()
        logger.info("JobManager stopped.")

    def pause(self):
        """Pauses the scheduler and stops running jobs."""
        self.running = False
        if self.scheduler.running:
            self.scheduler.pause()
        logger.info("JobManager paused.")

    def resume(self):
        """Resumes the scheduler."""
        self.running = True
        if self.scheduler.running:
            self.scheduler.resume()
        else:
            self.start()
        logger.info("JobManager resumed.")

    def update_jobs(self):
        """Updates or adds jobs based on current configuration."""
        # Update Job
        update_interval = config_manager.get("update_interval_hours", 1)
        # APScheduler handles replace_existing=True gracefully
        self.scheduler.add_job(
            self._track_job('check_updates', self.check_for_updates),
            'interval',
            hours=update_interval,
            id='check_updates',
            max_instances=1,
            coalesce=True,
            replace_existing=True
        )

        # Download Job (delayed 60s on initial start so user actions have priority after restarts)
        download_interval = config_manager.get("worker_sleep_min", 30.0)
        try:
            download_interval = float(download_interval)
        except (TypeError, ValueError):
            download_interval = 30.0

        self.scheduler.add_job(
            self._track_job('download_queue', self.process_download_queue),
            'interval',
            seconds=download_interval,
            next_run_time=datetime.now() + timedelta(seconds=60),
            id='download_queue',
            max_instances=1, # Prevent overlap
            replace_existing=True
        )

        # High-priority Queued Story Adds Job (processes user-queued story URLs as soon as cooldown clears)
        self.scheduler.add_job(
            self.process_queued_story_adds,
            'interval',
            seconds=15,
            id='queued_story_adds',
            max_instances=1,
            coalesce=True,
            replace_existing=True
        )

        # Metadata Check Job
        # Run infrequently, e.g., every 12 hours
        self.scheduler.add_job(
            self._track_job('check_metadata', self.check_missing_metadata),
            'interval',
            hours=12,
            id='check_metadata',
            max_instances=1,
            coalesce=True,
            replace_existing=True
        )

        # Daily Queue Health Check Job
        self.scheduler.add_job(
            self._track_job('queue_health_check', self.check_queue_health),
            'interval',
            hours=24,
            id='queue_health_check',
            max_instances=1,
            coalesce=True,
            replace_existing=True
        )

        # Database Backup Job
        # Run once a week
        self.scheduler.add_job(
            self._track_job('database_backup', self.create_database_backup),
            'interval',
            weeks=1,
            id='database_backup',
            max_instances=1,
            coalesce=True,
            replace_existing=True
        )

        logger.info(f"Jobs updated: check_updates (every {update_interval}h), download_queue (every {download_interval}s), check_metadata (every 12h), queue_health_check (every 24h), database_backup (every 1w)")
        for job in self.scheduler.get_jobs():
            logger.info(f"Scheduled job: {job}")

    def queue_story_add(self, url: str, profile_id: int = None, provider_key: str = None) -> dict:
        """
        Queues a user-requested story URL to be added automatically at top (interactive)
        priority as soon as the source's interactive cooldown clears. Deduplicates by canonical URL.
        """
        provider = None
        if provider_key and hasattr(self.story_manager, 'source_manager'):
            provider = self.story_manager.source_manager.get_provider_by_key(provider_key)
        if not provider and hasattr(self.story_manager, 'source_manager'):
            provider = self.story_manager.source_manager.get_provider_for_url(url)
        if not provider:
            raise ValueError(f"No provider found for URL: {url}")

        canonical_url = url
        if hasattr(self.story_manager, '_safe_normalize_story_url'):
            canonical_url = self.story_manager._safe_normalize_story_url(provider, url)
        source_key = resolve_source_key(
            provider_key or (provider.key if isinstance(getattr(provider, 'key', None), str) else None),
            canonical_url,
        )

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._pending_adds_lock:
            existing = self._pending_story_adds.get(canonical_url)
            if existing and existing.get("status") in ("queued", "adding"):
                item = dict(existing)
                item["already_queued"] = True
            else:
                entry = {
                    "url": canonical_url,
                    "profile_id": profile_id,
                    "provider_key": provider_key,
                    "source_key": source_key,
                    "status": "queued",
                    "queued_at": now_iso,
                    "story_id": None,
                    "error": None,
                }
                self._pending_story_adds[canonical_url] = entry
                item = dict(entry)
                item["already_queued"] = False

        item["cooldown_remaining_seconds"] = round(rate_limiter.is_in_cooldown(source_key), 1)
        return item

    def get_queued_story_adds(self) -> list:
        """Returns the current user-queued story additions with live cooldown countdowns."""
        now_utc = datetime.now(timezone.utc)
        result = []
        with self._pending_adds_lock:
            stale_keys = []
            for key, entry in self._pending_story_adds.items():
                # Keep completed/failed items visible for 10 minutes so the UI can show confirmation
                if entry["status"] in ("added", "failed") and entry.get("completed_at"):
                    try:
                        comp_dt = datetime.fromisoformat(entry["completed_at"])
                        if (now_utc - comp_dt) > timedelta(minutes=10):
                            stale_keys.append(key)
                            continue
                    except Exception:
                        pass
                item = dict(entry)
                item["cooldown_remaining_seconds"] = round(rate_limiter.is_in_cooldown(entry["source_key"]), 1)
                result.append(item)
            for k in stale_keys:
                self._pending_story_adds.pop(k, None)
        return result

    def process_queued_story_adds(self):
        """
        Attempts any user-queued story additions at highest (interactive) priority as soon
        as the source's interactive cooldown expires (while background jobs remain held off).
        """
        with self._pending_adds_lock:
            queued_urls = [
                k for k, v in self._pending_story_adds.items()
                if v.get("status") == "queued"
            ]
        if not queued_urls:
            return

        with rate_limiter.interactive_context():
            for canonical_url in queued_urls:
                with self._pending_adds_lock:
                    entry = self._pending_story_adds.get(canonical_url)
                    if not entry or entry.get("status") != "queued":
                        continue
                    source_key = entry["source_key"]
                    if rate_limiter.is_in_cooldown(source_key) > 0:
                        continue
                    entry["status"] = "adding"
                    profile_id = entry["profile_id"]
                    provider_key = entry["provider_key"]

                try:
                    story_id = self.story_manager.add_story(
                        canonical_url, profile_id=profile_id, provider_key=provider_key
                    )
                    with self._pending_adds_lock:
                        if canonical_url in self._pending_story_adds:
                            self._pending_story_adds[canonical_url]["status"] = "added"
                            self._pending_story_adds[canonical_url]["story_id"] = story_id
                            self._pending_story_adds[canonical_url]["error"] = None
                            self._pending_story_adds[canonical_url]["completed_at"] = datetime.now(timezone.utc).isoformat()
                    logger.info(f"Auto-added queued story {canonical_url} (ID: {story_id}).")
                except RateLimitError as rle:
                    with self._pending_adds_lock:
                        if canonical_url in self._pending_story_adds:
                            self._pending_story_adds[canonical_url]["status"] = "queued"
                            self._pending_story_adds[canonical_url]["error"] = str(rle)
                    logger.info(f"Queued story {canonical_url} still waiting on '{source_key}' cooldown: {rle}")
                except Exception as e:
                    with self._pending_adds_lock:
                        if canonical_url in self._pending_story_adds:
                            self._pending_story_adds[canonical_url]["status"] = "failed"
                            self._pending_story_adds[canonical_url]["error"] = str(e)
                            self._pending_story_adds[canonical_url]["completed_at"] = datetime.now(timezone.utc).isoformat()
                    logger.error(f"Failed to add queued story {canonical_url}: {e}")

    def create_database_backup(self):
        """
        Creates a scheduled database backup.
        """
        logger.info("Running scheduled database backup...")
        from .app import backup_manager
        if backup_manager:
            try:
                backup_manager.create_backup(is_auto=True)
            except Exception as e:
                logger.error(f"Failed to create scheduled database backup: {e}")

    def _touch_story_last_checked(self, story_id: int):
        """
        Updates a story's last_checked timestamp so stories that trigger HTTP 429
        or repeated errors rotate to the back of the polling queue instead of
        monopolizing the top slots every cycle.
        """
        session = SessionLocal()
        try:
            story = session.query(Story).filter(Story.id == story_id).first()
            if story:
                story.last_checked = func.now()
                session.commit()
        except Exception as e:
            logger.debug(f"Failed to bump last_checked for story {story_id}: {e}")
            session.rollback()
        finally:
            session.close()

    def check_queue_health(self):
        """
        Daily check inspecting per-source pending chapter backlogs and overdue monitored stories.
        - If a source is backing up AND has been clean (no 429s in 24h, not in error state),
          gently boosts its per-cycle poll/download caps (and nudges adapted RPM up).
        - If a source is backing up AND is rate-limited / in error state, notifies the user.
        - If a source's backlog has drained, gently steps any auto-boosted caps back to baseline.
        """
        logger.info("Running daily queue health check...")
        try:
            backlog_threshold = int(float(config_manager.get("queue_backlog_threshold", 50)))
        except (TypeError, ValueError):
            backlog_threshold = 50
        backlog_threshold = max(1, backlog_threshold)

        session = SessionLocal()
        pending_by_source = {}
        overdue_by_source = {}
        source_names = {}

        try:
            for src in session.query(Source).all():
                source_names[src.key] = src.name

            # 1. Pending chapters per source
            pending_rows = (
                session.query(Story, func.count(Chapter.id).label('cnt'))
                .join(Chapter, Chapter.story_id == Story.id)
                .filter(Chapter.status == 'pending')
                .group_by(Story.id)
                .all()
            )
            for story, cnt in pending_rows:
                skey = self._resolve_story_source_key(story)
                pending_by_source[skey] = pending_by_source.get(skey, 0) + cnt

            # 2. Overdue monitored stories per source (> 2x effective interval since last_checked)
            latest_chap_subq = (
                session.query(
                    Chapter.story_id.label('story_id'),
                    func.max(Chapter.published_date).label('latest_pub_date'),
                )
                .group_by(Chapter.story_id)
                .subquery()
            )
            story_rows = (
                session.query(Story, latest_chap_subq.c.latest_pub_date)
                .outerjoin(latest_chap_subq, Story.id == latest_chap_subq.c.story_id)
                .filter(Story.is_monitored == True)
                .all()
            )
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            for story, latest_pub_date in story_rows:
                policy = get_story_polling_policy(story, latest_chapter_date=latest_pub_date, now=now_utc)
                if policy["should_check"] and policy["interval_hours"] > 0:
                    last_chk = _to_naive_utc(story.last_checked)
                    if last_chk is None or (now_utc - last_chk).total_seconds() >= (policy["interval_hours"] * 3600.0 * 2.0):
                        skey = self._resolve_story_source_key(story)
                        overdue_by_source[skey] = overdue_by_source.get(skey, 0) + 1
        except Exception as e:
            logger.error(f"Error gathering queue health metrics: {e}")
            return
        finally:
            session.close()

        all_keys = set(pending_by_source.keys()) | set(overdue_by_source.keys()) | set(source_names.keys())
        adjustments = []

        for skey in sorted(all_keys):
            pending = pending_by_source.get(skey, 0)
            overdue = overdue_by_source.get(skey, 0)
            status = rate_limiter.get_status(skey)

            cur_polls = status["max_polls_per_cycle"]
            cfg_polls = status["configured_max_polls_per_cycle"]
            cur_downloads = status["max_downloads_per_cycle"]
            cfg_downloads = status["configured_max_downloads_per_cycle"]

            polls_backed_up = cur_polls > 0 and overdue > max(2, cur_polls)
            downloads_backed_up = pending >= backlog_threshold
            is_backed_up = polls_backed_up or downloads_backed_up

            # Check whether a 429 occurred within the last 24h
            recent_429 = status["consecutive_429s"] > 0 or status["in_error_state"]
            if not recent_429 and status.get("last_429_at"):
                try:
                    last_429_dt = datetime.fromisoformat(status["last_429_at"])
                    if last_429_dt.tzinfo is None:
                        last_429_dt = last_429_dt.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - last_429_dt) < timedelta(hours=24):
                        recent_429 = True
                except Exception:
                    pass

            if is_backed_up:
                if not recent_429:
                    new_polls = None
                    new_downloads = None
                    if polls_backed_up:
                        cap = max(20, cfg_polls * 2) if cfg_polls > 0 else 20
                        step = max(2, int(cur_polls * 0.25))
                        new_polls = min(cap, cur_polls + step)
                    if downloads_backed_up and cur_downloads > 0:
                        cap = max(20, cfg_downloads * 2) if cfg_downloads > 0 else 20
                        step = max(2, int(cur_downloads * 0.25))
                        new_downloads = min(cap, cur_downloads + step)

                    rate_limiter.adjust_queue_throughput(
                        skey,
                        max_polls_per_cycle=new_polls,
                        max_downloads_per_cycle=new_downloads,
                        nudge_rpm_up=status["is_adapted"],
                    )
                    msg = (
                        f"Queue health adjusted '{skey}' upward due to backlog "
                        f"(pending={pending}, overdue={overdue}): "
                        f"polls/cycle={new_polls or cur_polls}, downloads/cycle={new_downloads or cur_downloads}."
                    )
                    logger.info(msg)
                    adjustments.append(msg)
                else:
                    src_display = source_names.get(skey, skey)
                    warn_msg = (
                        f"Source '{src_display}' queue is backing up (pending chapters={pending}, "
                        f"overdue stories={overdue}) while rate-limited "
                        f"(adapted={status['rate_limit_requests_per_minute']} req/min, "
                        f"error_state={status['in_error_state']}). "
                        f"Automatic speedup skipped to avoid triggering further HTTP 429s."
                    )
                    logger.warning(warn_msg)
                    self.notification_manager.dispatch('on_source_error', {
                        'source_key': skey,
                        'source_name': src_display,
                        'alert_title': 'Queue Backlog While Rate-Limited',
                        'error': warn_msg,
                        'message': warn_msg,
                    })
                    adjustments.append(warn_msg)
            elif pending == 0 and overdue == 0:
                # Backlog cleared: gently step back any auto-boosted caps toward baseline
                step_polls = None
                step_downloads = None
                if cfg_polls > 0 and cur_polls > cfg_polls:
                    step_polls = max(cfg_polls, cur_polls - max(1, (cur_polls - cfg_polls) // 2))
                if cfg_downloads > 0 and cur_downloads > cfg_downloads:
                    step_downloads = max(cfg_downloads, cur_downloads - max(1, (cur_downloads - cfg_downloads) // 2))
                if step_polls is not None or step_downloads is not None:
                    rate_limiter.adjust_queue_throughput(
                        skey,
                        max_polls_per_cycle=step_polls,
                        max_downloads_per_cycle=step_downloads,
                    )
                    msg = f"Queue health stepped '{skey}' back toward baseline after backlog cleared."
                    logger.info(msg)
                    adjustments.append(msg)

        # Persist daily backlog snapshots per source so /sources can show 24h queue trends
        self._record_source_backlog_snapshots(pending_by_source, all_keys)

        if adjustments:
            session = SessionLocal()
            try:
                session.add(DownloadHistory(
                    event_type='system',
                    status='Success',
                    details="Queue Health Check: " + " | ".join(adjustments),
                ))
                session.commit()
            except Exception as e:
                logger.error(f"Failed to log queue health adjustments: {e}")
                session.rollback()
            finally:
                session.close()

    def _record_source_backlog_snapshots(self, pending_by_source: dict, source_keys):
        """Stores daily pending-chapter counts in Source.config['_stats'] for 24h delta display."""
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        session = SessionLocal()
        try:
            sources = session.query(Source).filter(Source.key.in_(list(source_keys))).all()
            for src in sources:
                cfg = {}
                if src.config:
                    try:
                        loaded = json.loads(src.config)
                        if isinstance(loaded, dict):
                            cfg = loaded
                    except Exception:
                        cfg = {}
                stats = cfg.get("_stats") if isinstance(cfg.get("_stats"), dict) else {}
                cur_pending = int(pending_by_source.get(src.key, 0))

                last_snap_at = stats.get("last_snapshot_at")
                should_shift = True
                if last_snap_at:
                    try:
                        prev_dt = datetime.fromisoformat(last_snap_at)
                        if prev_dt.tzinfo is None:
                            prev_dt = prev_dt.replace(tzinfo=timezone.utc)
                        # Only shift yesterday's baseline once >= 18h have passed
                        should_shift = (now_utc - prev_dt) >= timedelta(hours=18)
                    except Exception:
                        should_shift = True

                if "last_pending" not in stats:
                    stats["prev_pending"] = cur_pending
                    stats["prev_snapshot_at"] = now_iso
                elif should_shift:
                    stats["prev_pending"] = stats.get("last_pending", cur_pending)
                    stats["prev_snapshot_at"] = last_snap_at or now_iso

                stats["last_pending"] = cur_pending
                stats["last_snapshot_at"] = now_iso
                cfg["_stats"] = stats
                src.config = json.dumps(cfg)
            session.commit()
        except Exception as e:
            logger.debug(f"Could not persist daily backlog snapshots: {e}")
            session.rollback()
        finally:
            session.close()

    def _get_source_modes(self, session) -> dict:
        """Returns a mapping of canonical source_key -> effective mode ('enabled', 'monitor_only', 'disabled')."""
        try:
            return {
                resolve_source_key(s.key): s.effective_mode
                for s in session.query(Source).all()
            }
        except Exception:
            return {}

    def _get_disabled_source_keys(self, session) -> set:
        """Returns the set of source keys explicitly disabled in the Sources table."""
        return {
            key for key, mode in self._get_source_modes(session).items()
            if mode == 'disabled'
        }

    def _get_provider_feed_source_key(self, story_url: str, provider_name: str = None):
        """
        Returns the canonical separate rate-limit bucket key for a provider's syndication feed
        if the provider supports feed-based updates and isolates them in a separate bucket.
        """
        if not hasattr(self.story_manager, 'source_manager') or not self.story_manager.source_manager:
            return None
        provider = None
        if provider_name:
            provider = self.story_manager.source_manager.get_provider_by_key(provider_name)
        if not provider:
            provider = self.story_manager.source_manager.get_provider_for_url(story_url)
        if not provider:
            return None
        supports_fn = getattr(provider, 'supports_feed_updates', None)
        if not (callable(supports_fn) and supports_fn()):
            return None
        feed_key = getattr(provider, 'feed_source_key', None)
        if isinstance(feed_key, str) and feed_key.strip():
            return resolve_source_key(feed_key)
        return None

    def check_missing_metadata(self):
        """
        Checks for missing metadata in stories and attempts to retrieve it.
        """
        logger.info("Running scheduled metadata check...")
        try:
            with rate_limiter.polling_context():
                self.story_manager.fill_missing_metadata()
        finally:
            from .browser_manager import BrowserManager
            BrowserManager.close()

    def _resolve_story_source_key(self, story: Story) -> str:
        """Resolves the canonical source key for a Story."""
        if getattr(story, 'provider_name', None):
            return resolve_source_key(story.provider_name, story.source_url)
        provider = None
        if hasattr(self.story_manager, 'source_manager') and self.story_manager.source_manager:
            try:
                provider = self.story_manager.source_manager.get_provider_for_url(story.source_url)
            except Exception:
                provider = None
        provider_key = getattr(provider, 'key', None)
        if not isinstance(provider_key, str):
            provider_key = None
        return resolve_source_key(provider_key, story.source_url)

    def _provider_uses_polite_requester(self, story_url: str, provider_name: str = None) -> bool:
        """Returns True if the resolved provider uses PoliteRequester (which enforces rate_limiter per HTTP call)."""
        if not hasattr(self.story_manager, 'source_manager') or not self.story_manager.source_manager:
            return False
        provider = None
        if provider_name:
            provider = self.story_manager.source_manager.get_provider_by_key(provider_name)
        if not provider:
            provider = self.story_manager.source_manager.get_provider_for_url(story_url)
        return isinstance(getattr(provider, 'requester', None), PoliteRequester)

    def check_for_updates(self):
        """
        Checks for updates for monitored stories that are due according to their
        adaptive polling policy (completed/stale/dormant/active) and per-source limits.
        Interleaves due stories across sources and backs off cleanly on HTTP 429.
        """
        if self._is_checking_updates:
            logger.info("Skipping update check: already running.")
            return

        self._is_checking_updates = True
        try:
            logger.info("Checking for updates...")
            session = SessionLocal()

            due_by_source = {}
            total_monitored = 0
            skipped_counts = {"completed": 0, "dormant": 0, "stale": 0, "active": 0, "capped": 0, "disabled": 0}

            try:
                disabled_sources = self._get_disabled_source_keys(session)

                # Query monitored stories together with each story's latest chapter published_date
                latest_chap_subq = (
                    session.query(
                        Chapter.story_id.label('story_id'),
                        func.max(Chapter.published_date).label('latest_pub_date'),
                    )
                    .group_by(Chapter.story_id)
                    .subquery()
                )

                rows = (
                    session.query(Story, latest_chap_subq.c.latest_pub_date)
                    .outerjoin(latest_chap_subq, Story.id == latest_chap_subq.c.story_id)
                    .filter(Story.is_monitored == True)
                    .all()
                )

                total_monitored = len(rows)

                for story, latest_pub_date in rows:
                    source_key = self._resolve_story_source_key(story)
                    if source_key in disabled_sources:
                        skipped_counts["disabled"] += 1
                        logger.debug(f"Skipping update check for '{story.title}': source '{source_key}' is disabled.")
                        continue

                    policy = get_story_polling_policy(story, latest_chapter_date=latest_pub_date)
                    if not policy["should_check"]:
                        tier = policy["tier"]
                        skipped_counts[tier] = skipped_counts.get(tier, 0) + 1
                        logger.debug(f"Skipping update check for '{story.title}' (ID: {story.id}): {policy['reason']}")
                        continue

                    sort_ts = _to_naive_utc(story.last_checked) or datetime.min
                    due_by_source.setdefault(source_key, []).append(
                        (sort_ts, story.id, story.source_url, story.provider_name)
                    )
            except Exception as e:
                logger.error(f"Error fetching monitored stories: {e}")
                due_by_source = {}
            finally:
                session.close()

            # Sort each source's due stories oldest-checked first and apply per-source cycle cap
            queues = []
            for source_key in sorted(due_by_source.keys()):
                items = due_by_source[source_key]
                items.sort(key=lambda item: (item[0], item[1]))
                max_polls = rate_limiter.get_effective_limits(source_key)["max_polls_per_cycle"]
                if max_polls > 0 and len(items) > max_polls:
                    skipped_counts["capped"] += len(items) - max_polls
                    items = items[:max_polls]
                queues.append((source_key, items))

            # Interleave round-robin across sources so bursts don't concentrate on one host
            interleaved = []
            idx = 0
            while True:
                added_any = False
                for source_key, items in queues:
                    if idx < len(items):
                        _, story_id, story_url, provider_name = items[idx]
                        interleaved.append((story_id, source_key, story_url, provider_name))
                        added_any = True
                if not added_any:
                    break
                idx += 1

            logger.info(
                f"Update check selected {len(interleaved)}/{total_monitored} monitored stories "
                f"(skipped: completed={skipped_counts['completed']}, dormant={skipped_counts['dormant']}, "
                f"stale={skipped_counts['stale']}, recent={skipped_counts['active']}, "
                f"capped={skipped_counts['capped']}, disabled={skipped_counts['disabled']})."
            )

            rate_limited_sources = set()
            forbidden_counts = {}

            with rate_limiter.polling_context():
                for story_id, source_key, story_url, provider_name in interleaved:
                    if not self.running:
                        logger.info("Stopping update check due to shutdown signal.")
                        break

                    page_blocked = (
                        source_key in rate_limited_sources
                        or rate_limiter.is_in_error_state(source_key)
                        or rate_limiter.is_background_in_cooldown(source_key) > 0
                    )
                    feed_only = False

                    if page_blocked:
                        feed_key = self._get_provider_feed_source_key(story_url, provider_name)
                        if feed_key:
                            if (
                                feed_key in rate_limited_sources
                                or rate_limiter.is_in_error_state(feed_key)
                                or rate_limiter.is_background_in_cooldown(feed_key) > 0
                            ):
                                if feed_key not in rate_limited_sources:
                                    logger.warning(
                                        f"Skipping remaining '{source_key}' feed checks: "
                                        f"feed bucket '{feed_key}' is rate-limited or in Error State."
                                    )
                                    rate_limited_sources.add(feed_key)
                                continue
                            feed_only = True
                        else:
                            if source_key not in rate_limited_sources:
                                if rate_limiter.is_in_error_state(source_key):
                                    logger.warning(
                                        f"Skipping '{source_key}' stories: source is flagged in Error State. "
                                        f"Reset it on the Sources page once ready."
                                    )
                                else:
                                    cooldown = rate_limiter.is_background_in_cooldown(source_key)
                                    logger.info(
                                        f"Skipping remaining '{source_key}' stories for this cycle: "
                                        f"background polling held off ({cooldown:.0f}s remaining)."
                                    )
                                rate_limited_sources.add(source_key)
                            continue

                    acquired_direct = False
                    dedup_key = f"story_check:{story_id}"
                    try:
                        # For non-PoliteRequester providers (e.g. Playwright/direct requests),
                        # still enforce the global per-source priority queue once per story check.
                        if not feed_only and not self._provider_uses_polite_requester(story_url, provider_name):
                            rate_limiter.acquire(source_key, dedup_key=dedup_key)
                            acquired_direct = True

                        if feed_only:
                            self.story_manager.check_story_updates(story_id, feed_only=True)
                        else:
                            self.story_manager.check_story_updates(story_id)
                        forbidden_counts[source_key] = 0
                    except DuplicateQueueItemError:
                        logger.debug(f"Story {story_id} is already queued/in-flight for '{source_key}'; skipping duplicate.")
                    except RateLimitError as rle:
                        blocked_bucket = resolve_source_key(rle.source_key) if getattr(rle, 'source_key', None) else source_key
                        rate_limited_sources.add(blocked_bucket)
                        # Rotate this story to the back of the queue so a story that repeatedly
                        # triggers 429s cannot block other stories indefinitely.
                        self._touch_story_last_checked(story_id)
                        logger.warning(
                            f"Rate limit hit for source '{blocked_bucket}' while checking story {story_id}: {rle}. "
                            f"Rotated story to back of queue and deferring remaining '{blocked_bucket}' requests."
                        )
                    except Exception as e:
                        # Rotate failing stories too so a permanently broken story doesn't starve the cap.
                        self._touch_story_last_checked(story_id)
                        err_str = str(e)
                        if "403" in err_str or "bot-check" in err_str.lower() or "checking your connection" in err_str.lower():
                            forbidden_counts[source_key] = forbidden_counts.get(source_key, 0) + 1
                            if forbidden_counts[source_key] >= 2:
                                rate_limited_sources.add(source_key)
                                logger.warning(
                                    f"Source '{source_key}' returned repeated HTTP 403 / bot-check errors. "
                                    f"Skipping remaining '{source_key}' stories for this cycle."
                                )
                        logger.error(f"Error updating story {story_id}: {e}")
                    finally:
                        if acquired_direct:
                            rate_limiter.release(source_key, dedup_key)
        finally:
            self._is_checking_updates = False
            from .browser_manager import BrowserManager
            BrowserManager.close()

    def process_download_queue(self):
        """
        Downloads pending chapters until queue is empty.
        Chapters from sources that are currently rate-limited are deferred cleanly
        without being marked as failed.
        """
        logger.info("Checking download queue for pending chapters...")

        # Track downloaded chapters per story across batched cycles for full-story compilation
        downloaded_chapters = self._downloaded_chapters_batch
        skipped_story_ids = set()
        rate_limited_sources = set()
        capped_sources = set()
        disabled_logged_sources = set()
        attempted_batch_story_ids = set()
        downloads_per_source = {}

        # Load source modes once at start of pass
        init_session = SessionLocal()
        try:
            source_modes = self._get_source_modes(init_session)
            disabled_sources = {k for k, m in source_modes.items() if m == 'disabled'}
            monitor_only_sources = {k for k, m in source_modes.items() if m == 'monitor_only'}
        finally:
            init_session.close()

        with rate_limiter.download_context():
            while self.running:
                session = SessionLocal()
                try:
                    # Prioritize stories with fewer pending chapters, excluding deferred stories
                    base_filter = [Chapter.status == 'pending']
                    if skipped_story_ids:
                        base_filter.append(Chapter.story_id.notin_(skipped_story_ids))

                    # 1. Count pending chapters per story
                    subquery = (
                        session.query(Chapter.story_id, func.count(Chapter.id).label('pending_count'))
                        .filter(*base_filter)
                        .group_by(Chapter.story_id)
                        .subquery()
                    )

                    # 2. Find the story with the fewest pending chapters
                    best_story_row = (
                        session.query(subquery.c.story_id)
                        .order_by(subquery.c.pending_count.asc())
                        .first()
                    )

                    chapter = None
                    if best_story_row:
                        # 3. Get the oldest pending chapter for that story
                        chapter = (
                            session.query(Chapter)
                            .filter(Chapter.story_id == best_story_row.story_id, Chapter.status == 'pending')
                            .order_by(Chapter.id.asc())
                            .with_for_update()
                            .first()
                        )

                    # Fallback to global oldest if priority selection fails (e.g. race condition)
                    if not chapter:
                        chapter = (
                            session.query(Chapter)
                            .filter(*base_filter)
                            .order_by(Chapter.id.asc())
                            .with_for_update()
                            .first()
                        )

                    if not chapter:
                        # No more eligible chapters
                        logger.debug("No pending chapters found.")
                        break

                    story = chapter.story
                    source_key = self._resolve_story_source_key(story)

                    if source_key in disabled_sources:
                        if source_key not in disabled_logged_sources:
                            logger.info(f"Skipping downloads for source '{source_key}': source is disabled.")
                            disabled_logged_sources.add(source_key)
                        skipped_story_ids.add(story.id)
                        continue

                    if source_key in monitor_only_sources:
                        if source_key not in disabled_logged_sources:
                            logger.info(f"Skipping downloads for source '{source_key}': source is in Monitor Only mode.")
                            disabled_logged_sources.add(source_key)
                        skipped_story_ids.add(story.id)
                        continue

                    if rate_limiter.is_in_error_state(source_key):
                        if source_key not in rate_limited_sources:
                            logger.warning(
                                f"Deferring downloads for source '{source_key}': source is in Error State."
                            )
                            rate_limited_sources.add(source_key)
                        skipped_story_ids.add(story.id)
                        continue

                    if source_key in rate_limited_sources or rate_limiter.is_background_in_cooldown(source_key) > 0:
                        if source_key not in rate_limited_sources:
                            cooldown = rate_limiter.is_background_in_cooldown(source_key)
                            logger.info(
                                f"Deferring downloads for source '{source_key}' "
                                f"({cooldown:.0f}s background hold-off remaining)."
                            )
                            rate_limited_sources.add(source_key)
                        skipped_story_ids.add(story.id)
                        continue

                    # Prevent newly added multi-chapter stories from bursting past safe batch sizes
                    max_downloads = rate_limiter.get_effective_limits(source_key)["max_downloads_per_cycle"]
                    if max_downloads > 0 and downloads_per_source.get(source_key, 0) >= max_downloads:
                        if source_key not in capped_sources:
                            logger.info(
                                f"Reached per-cycle download cap ({max_downloads}) for source '{source_key}'. "
                                f"Remaining chapters will continue in subsequent cycles."
                            )
                            capped_sources.add(source_key)
                        skipped_story_ids.add(story.id)
                        continue

                    logger.info(f"Processing chapter: {chapter.title} (ID: {chapter.id}) from story: {story.title}")

                    acquired_direct = False
                    dedup_key = f"chapter:{chapter.id}"
                    try:
                        # The Download: Use the provider to get the content.
                        provider = None
                        if getattr(story, 'provider_name', None):
                            provider = self.story_manager.source_manager.get_provider_by_key(story.provider_name)
                        if not provider:
                            provider = self.story_manager.source_manager.get_provider_for_url(story.source_url)
                        if not provider:
                            raise ValueError(f"No provider found for story URL: {story.source_url}")

                        # Full-work batch optimization (e.g. AO3 ?view_full_work=true split into chapters):
                        # downloads multiple pending chapters in ONE HTTP request while preserving
                        # individual chapter files for both the web reader and Kindle EPUBs.
                        saved_chapters = []
                        batch_fn = getattr(provider, 'get_batch_chapter_contents', None)
                        if callable(batch_fn) and story.id not in attempted_batch_story_ids:
                            pending_for_story = (
                                session.query(Chapter)
                                .filter(Chapter.story_id == story.id, Chapter.status == 'pending')
                                .order_by(Chapter.index.asc(), Chapter.id.asc())
                                .all()
                            )
                            if len(pending_for_story) >= 2:
                                attempted_batch_story_ids.add(story.id)
                                chapter_specs = [
                                    {'id': c.id, 'url': c.source_url, 'index': c.index, 'title': c.title}
                                    for c in pending_for_story
                                ]
                                batch_contents = batch_fn(story.source_url, chapter_specs)
                                if isinstance(batch_contents, dict) and batch_contents:
                                    logger.info(
                                        f"Bulk-fetched {len(batch_contents)}/{len(pending_for_story)} chapters "
                                        f"for '{story.title}' in a single request."
                                    )
                                    for pending_chap in pending_for_story:
                                        chap_html = batch_contents.get(pending_chap.source_url)
                                        if not chap_html:
                                            continue
                                        filepath = self.library_manager.get_chapter_absolute_path(story, pending_chap)
                                        self.library_manager.ensure_directories(filepath.parent)
                                        chap_html = self.story_manager._process_chapter_images(chap_html, story, filepath)
                                        with open(filepath, 'w', encoding='utf-8') as f:
                                            f.write(chap_html)
                                        pending_chap.local_path = str(filepath)
                                        pending_chap.is_downloaded = True
                                        pending_chap.status = 'downloaded'
                                        session.add(DownloadHistory(
                                            chapter_id=pending_chap.id,
                                            story_id=story.id,
                                            status='downloaded',
                                            details=f"Downloaded (full-work split) to {os.path.basename(filepath)}"
                                        ))
                                        saved_chapters.append(pending_chap)

                                    if saved_chapters:
                                        session.commit()
                                        downloads_per_source[source_key] = downloads_per_source.get(source_key, 0) + 1

                        if not saved_chapters:
                            if not isinstance(getattr(provider, 'requester', None), PoliteRequester):
                                rate_limiter.acquire(source_key, dedup_key=dedup_key)
                                acquired_direct = True

                            import random
                            import time
                            time.sleep(random.uniform(1.5, 3.5))

                            content = provider.get_chapter_content(chapter.source_url)

                            # Use LibraryManager for path
                            filepath = self.library_manager.get_chapter_absolute_path(story, chapter)
                            self.library_manager.ensure_directories(filepath.parent)

                            # Process images
                            content = self.story_manager._process_chapter_images(content, story, filepath)

                            # Write file to disk
                            with open(filepath, 'w', encoding='utf-8') as f:
                                f.write(content)

                            # The Update: Once the file is written to disk, update the status from pending to downloaded.
                            chapter.local_path = str(filepath)
                            chapter.is_downloaded = True
                            chapter.status = 'downloaded'

                            history = DownloadHistory(
                                chapter_id=chapter.id,
                                story_id=story.id,
                                status='downloaded',
                                details=f"Downloaded successfully to {os.path.basename(filepath)}"
                            )
                            session.add(history)

                            session.commit()
                            downloads_per_source[source_key] = downloads_per_source.get(source_key, 0) + 1
                            saved_chapters.append(chapter)
                            logger.info(f"Successfully downloaded: {chapter.title}")

                        # Track for batch compilation (using detached object attributes)
                        from types import SimpleNamespace
                        if story.id not in downloaded_chapters:
                            downloaded_chapters[story.id] = []
                        for saved_ch in saved_chapters:
                            chapter_info = SimpleNamespace(
                                id=saved_ch.id,
                                title=saved_ch.title,
                                index=saved_ch.index,
                                volume_number=saved_ch.volume_number,
                                volume_title=saved_ch.volume_title,
                                local_path=saved_ch.local_path
                            )
                            downloaded_chapters[story.id].append(chapter_info)
                        last_saved_chapter = saved_chapters[-1]

                        # Check for remaining pending/failed chapters for this story
                        remaining_count = session.query(Chapter).filter(
                            Chapter.story_id == story.id,
                            Chapter.status.in_(['pending', 'failed'])
                        ).count()

                        if remaining_count == 0:
                            logger.info(f"Story {story.title} download complete (no pending/failed chapters). Compiling ebook...")

                            try:
                                # Compile ebook
                                from .ebook_builder import EbookBuilder
                                builder = EbookBuilder()

                                batch = downloaded_chapters.get(story.id, [])
                                batch.sort(key=lambda x: x.index if hasattr(x, 'index') and x.index is not None else -1)

                                total_chapters = session.query(Chapter).filter(Chapter.story_id == story.id).count()

                                # Determine type
                                file_type = 'group'
                                msg_title = "New Chapters"
                                ebook_path = ""

                                # If batch covers almost all chapters (allow small margin for retries?), treat as full
                                if len(batch) >= total_chapters:
                                    file_type = 'full'
                                    msg_title = "Full Story Download"
                                    ebook_path = builder.compile_full_story(story.id)
                                else:
                                    if len(batch) == 1:
                                        file_type = 'single'
                                        msg_title = f"New Chapter: {batch[0].title}"
                                    else:
                                        file_type = 'group'
                                        msg_title = f"New Chapters ({len(batch)})"

                                    if batch:
                                        ebook_path = builder.compile_custom_range(story.id, batch, file_type=file_type)
                                    else:
                                        # Fallback if batch empty (should not happen in normal flow)
                                        logger.warning("Batch empty but remaining count 0. Compiling full story.")
                                        file_type = 'full'
                                        ebook_path = builder.compile_full_story(story.id)

                                logger.info(f"Ebook compiled at {ebook_path} (Type: {file_type})")

                                # Notify success
                                self.notification_manager.dispatch('on_download', {
                                    'story_title': story.title,
                                    'chapter_title': msg_title,
                                    'chapter_id': last_saved_chapter.id,
                                    'story_id': story.id,
                                    'file_path': ebook_path,
                                    'new_chapters_count': len(batch)
                                })

                                # Clear batch for this story
                                if story.id in downloaded_chapters:
                                    del downloaded_chapters[story.id]

                            except Exception as e:
                                logger.error(f"Failed to compile ebook: {e}")
                                self.notification_manager.dispatch('on_failure', {
                                    'story_title': story.title,
                                    'chapter_title': "Ebook Compilation",
                                    'story_id': story.id,
                                    'error': f"Failed to compile ebook: {str(e)}"
                                })
                        else:
                            logger.debug(f"Story {story.title} has {remaining_count} remaining items. Skipping notification.")

                    except DuplicateQueueItemError:
                        logger.debug(f"Chapter {chapter.id} already queued/in-flight for '{source_key}'; skipping.")
                        skipped_story_ids.add(story.id)
                        session.rollback()

                    except RateLimitError as rle:
                        logger.warning(
                            f"Rate limit hit while downloading '{chapter.title}' from '{source_key}': {rle}. "
                            f"Leaving chapter pending and deferring remaining '{source_key}' downloads."
                        )
                        rate_limited_sources.add(source_key)
                        skipped_story_ids.add(story.id)
                        session.rollback()

                    except Exception as e:
                        logger.error(f"Failed to download chapter {chapter.title}: {e}")
                        # Error Handling: If the download fails, change the status to failed so we can track it.
                        chapter.status = 'failed'

                        history = DownloadHistory(
                            chapter_id=chapter.id,
                            story_id=story.id,
                            status='failed',
                            details=str(e)
                        )
                        session.add(history)

                        session.commit()

                        # Notify failure
                        self.notification_manager.dispatch('on_failure', {
                            'story_title': story.title,
                            'chapter_title': chapter.title,
                            'chapter_id': chapter.id,
                            'story_id': story.id,
                            'error': str(e)
                        })
                    finally:
                        if acquired_direct:
                            rate_limiter.release(source_key, dedup_key)

                except Exception as e:
                    logger.error(f"Worker loop error: {e}")
                    session.rollback()
                    # Break to avoid infinite loop on DB error
                    break
                finally:
                    session.close()

        logger.info("Download queue empty or processing stopped.")
        
        from .browser_manager import BrowserManager
        BrowserManager.close()
