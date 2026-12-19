# Chrono memory buffer. main.graceful_shutdown saves it via v7_router.GLOBAL_MEMORY_BUFFER.
import logging
from app.chrono_buffer_v77_ultimate import ChronoBufferV77Ultimate

logger = logging.getLogger("app.routers.v7_core")

GLOBAL_MEMORY_BUFFER = ChronoBufferV77Ultimate(max_personal=100000, max_shared=10000, storage_path="/data/skv/chrono_buffer")
# Инициализируем persistence явно
# Загружаем буфер из хранилища
if GLOBAL_MEMORY_BUFFER.persistence.load():
    logger.info("[SKV] Buffer loaded from /data/skv/chrono_buffer")
else:
    logger.warning("[SKV] Failed to load buffer, using empty")
