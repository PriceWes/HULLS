import importlib
import sys
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_config_module = None
_last_modified_time = None
_config_lock = threading.Lock()


def get_config():
    global _config_module, _last_modified_time

    config_path = Path(__file__).parent / "config.py"

    with _config_lock:
        current_mtime = config_path.stat().st_mtime if config_path.exists() else None

        if _config_module is None or current_mtime != _last_modified_time:
            logger.info("Reloading configuration from config.py")
            try:
                if "config" in sys.modules:                    
                    importlib.reload(sys.modules["config"])
                else:                    
                    import config 
                
                _config_module = sys.modules["config"]
                _last_modified_time = current_mtime

                logger.info("  COURIER_COST_PER_KM : %s", _config_module.COURIER_COST_PER_KM)
                logger.info("  MATATU_FARE_PER_SEG : %s", _config_module.MATATU_FARE_PER_SEG)
                logger.info("  COURIER_SPEED_KMH   : %s", _config_module.COURIER_SPEED_KMH)
                logger.info("  MATATU_SPEED_KMH    : %s", _config_module.MATATU_SPEED_KMH)
                logger.info("  COURIER_FLEET_SIZE  : %s", _config_module.COURIER_FLEET_SIZE)
                logger.info("  COURIER_RELIABILITY : %s", _config_module.COURIER_RELIABILITY)
                logger.info("  MATATU_RELIABILITY  : %s", _config_module.MATATU_RELIABILITY_DEFAULT)

            except Exception as e:
                logger.error("Failed to reload config: %s", e)
                if _config_module is None:
                    raise

        return _config_module


def start_config_watcher(interval_seconds: float = 2.0):   
    def _watcher():
        while True:
            time.sleep(interval_seconds)
            try:
                get_config()
            except Exception as e:
                logger.error("Config watcher error: %s", e)

    t = threading.Thread(target=_watcher, daemon=True, name="config-watcher")
    t.start()
    logger.info("Config file watcher started (checks every %ss)", interval_seconds)
    return t
