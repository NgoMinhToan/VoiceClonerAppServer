import asyncio
import hashlib
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("VoiceClonerAppServer.CacheService")

STORAGE_DIR = Path(__file__).resolve().parent.parent / "storage"
AUDIO_CACHE_DIR = STORAGE_DIR / "audio_cache"
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)


class CacheService:
    def __init__(self, cache_dir: Optional[Path] = None):
        self.cache_dir = cache_dir or AUDIO_CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def get_cache_key(
        self,
        voice_id: str,
        text: str,
        smart_pause: bool = True,
        sample_rate: int = 48000,
        emotion: int = 0,
    ) -> str:
        """
        Generate deterministic SHA-256 cache key.
        Speed and pitch are handled client-side in the player for zero-latency tuning,
        so the worker always renders them neutral and they stay out of the key.
        Emotion and smart_pause change the synthesized audio, so they are part of it.
        """
        norm_text = text.strip()
        payload = f"{voice_id}:{norm_text}:{smart_pause}:e{int(emotion)}:{sample_rate}hz"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get_cached_file(self, cache_key: str) -> Optional[Path]:
        """Return path to cached WAV file if it exists and contains valid audio data."""
        p = self.cache_dir / f"{cache_key}.wav"
        if p.exists() and p.is_file() and p.stat().st_size > 44:
            self._touch(p)
            return p
        return None

    @staticmethod
    def _touch(p: Path) -> None:
        """Mark a cache entry as recently used so cleanup evicts least-recently-used first."""
        try:
            os.utime(p, None)
        except OSError:
            pass

    def save_cache(self, cache_key: str, wav_bytes: bytes) -> Path:
        """Atomically persist synthesized WAV audio bytes to cache file."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        p = self.cache_dir / f"{cache_key}.wav"
        temp_p = self.cache_dir / f"{cache_key}.tmp_{id(wav_bytes)}"
        try:
            temp_p.write_bytes(wav_bytes)
            temp_p.replace(p)
            logger.info(f"Saved audio cache: {p.name} ({len(wav_bytes)} bytes @ 48kHz)")
            return p
        except Exception as e:
            if temp_p.exists():
                try:
                    temp_p.unlink()
                except Exception:
                    pass
            logger.warning(f"Could not persist audio cache {p.name}: {e}")
            raise

    def get_unbilled_cached_file(self, cache_key: str) -> Optional[Path]:
        p = self.cache_dir / f"unbilled_{cache_key}.wav"
        if p.exists() and p.is_file():
            if p.stat().st_size <= 44:
                try:
                    p.unlink(missing_ok=True)
                except Exception as e:
                    logger.warning(f"Could not delete corrupt unbilled cache {p.name}: {e}")
                return None
            return p
        return None

    def save_unbilled_cache(self, cache_key: str, wav_bytes: bytes) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        p = self.cache_dir / f"unbilled_{cache_key}.wav"
        temp_p = self.cache_dir / f"unbilled_{cache_key}.tmp_{id(wav_bytes)}"
        try:
            temp_p.write_bytes(wav_bytes)
            temp_p.replace(p)
            logger.info(f"Saved unbilled audio cache: {p.name} ({len(wav_bytes)} bytes @ 48kHz)")
            return p
        except Exception as e:
            if temp_p.exists():
                try:
                    temp_p.unlink()
                except Exception:
                    pass
            logger.warning(f"Could not persist unbilled audio cache {p.name}: {e}")
            raise

    def promote_unbilled_cache(self, cache_key: str) -> Optional[Path]:
        unbilled_p = self.cache_dir / f"unbilled_{cache_key}.wav"
        dest_p = self.cache_dir / f"{cache_key}.wav"
        if not unbilled_p.exists():
            if dest_p.exists() and dest_p.stat().st_size > 44:
                return dest_p
            return None

        try:
            if dest_p.exists():
                unbilled_p.unlink(missing_ok=True)
                return dest_p
            unbilled_p.replace(dest_p)
            logger.info(f"Promoted unbilled audio cache {unbilled_p.name} -> {dest_p.name}")
            return dest_p
        except Exception as e:
            logger.warning(f"Could not promote unbilled cache {cache_key}: {e}")
            if dest_p.exists():
                return dest_p
            raise


    # A temp file older than this belongs to a write that crashed midway.
    STALE_TEMP_SECONDS = 3600

    def cleanup(self, max_size_mb: int, ttl_days: int, now: Optional[float] = None) -> Dict[str, int]:
        """Evict expired entries, then the least recently used ones over the size cap.

        Entries expire `ttl_days` after their last use (cache hits refresh the
        file's mtime). Unbilled entries follow the same rules.
        """
        now = time.time() if now is None else now
        ttl_seconds = ttl_days * 86400
        max_bytes = max_size_mb * 1024 * 1024
        deleted = 0
        freed = 0
        kept = []
        if not self.cache_dir.exists():
            return {"deleted": 0, "freed_bytes": 0, "remaining_bytes": 0}

        for item in self.cache_dir.iterdir():
            try:
                if not item.is_file():
                    continue
                st = item.stat()
            except OSError:
                continue
            age = now - st.st_mtime
            is_temp = ".tmp_" in item.name
            expired = (is_temp and age > self.STALE_TEMP_SECONDS) or (
                not is_temp and item.suffix == ".wav" and age > ttl_seconds
            )
            if expired:
                if self._remove(item):
                    deleted += 1
                    freed += st.st_size
            elif item.suffix == ".wav":
                kept.append((st.st_mtime, st.st_size, item))

        total = sum(size for _, size, _ in kept)
        if total > max_bytes:
            for _, size, item in sorted(kept, key=lambda entry: entry[0]):
                if total <= max_bytes:
                    break
                if self._remove(item):
                    deleted += 1
                    freed += size
                    total -= size

        if deleted:
            logger.info(f"Audio cache cleanup removed {deleted} files ({freed:,} bytes); {total:,} bytes remain.")
        return {"deleted": deleted, "freed_bytes": freed, "remaining_bytes": total}

    @staticmethod
    def _remove(item: Path) -> bool:
        try:
            item.unlink(missing_ok=True)
            return True
        except OSError as e:
            logger.warning(f"Could not evict cache file {item.name}: {e}")
            return False

    async def run_periodic_cleanup(self, get_config: Callable[[], Any]) -> None:
        """Run `cleanup` every `clean_interval_sec`, re-reading config each cycle."""
        while True:
            config = get_config()
            try:
                await asyncio.to_thread(self.cleanup, config.max_size_mb, config.ttl_days)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"Audio cache cleanup failed: {e}")
            await asyncio.sleep(config.clean_interval_sec)

    def purge_cache(self) -> int:
        """Purge all cached audio WAV files and return the number of deleted files."""
        deleted_count = 0
        if not self.cache_dir.exists():
            return 0
        for item in self.cache_dir.glob("*.wav"):
            try:
                if item.is_file():
                    item.unlink()
                    deleted_count += 1
            except Exception as e:
                logger.warning(f"Could not delete cache file {item.name}: {e}")
        logger.info(f"Purged {deleted_count} audio cache files.")
        return deleted_count


cache_service = CacheService()
