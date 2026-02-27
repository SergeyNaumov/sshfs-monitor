import subprocess
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from configparser import ConfigParser
import os
import asyncio
from datetime import datetime
import logging
from pathlib import Path

# Настройка логирования: вывод в консоль с временем и уровнем
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)
ACTIVE_MOUNTS = set()
CONNECTION_ERRORS = {}
MAX_ERRORS_BEFORE_REMOUNT = 3


app = FastAPI()

# Монтируем папку static для статических файлов
app.mount("/static", StaticFiles(directory="static"), name="static")

# Путь к конфигурационному файлу
CONFIG_FILE = "./sshfs_connections.conf"

# Чтение конфигурации
def read_config():
    config = ConfigParser()
    config.read(CONFIG_FILE)
    return config


def is_mounted_and_healthy(mount_point, timeout=2):
    """Проверяет, что точка смонтирована И доступна (с таймаутом!)"""
    import threading

    # 1. Быстрая проверка /proc/mounts
    try:
        with open('/proc/mounts', 'r') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == mount_point:
                    break
            else:
                return False
    except Exception as e:
        logger.error(f"Ошибка чтения /proc/mounts: {e}")
        return False

    # 2. Проверка os.stat() в отдельном потоке с таймаутом
    stat_result = {'success': False, 'error': None}

    def check_stat():
        try:
            os.stat(mount_point)
            stat_result['success'] = True
        except OSError as e:
            stat_result['error'] = e
        except Exception as e:
            stat_result['error'] = e

    thread = threading.Thread(target=check_stat)
    thread.daemon = True
    thread.start()
    thread.join(timeout)

    if thread.is_alive():
        logger.warning(f"⚠️ Таймаут проверки {mount_point} ({timeout} сек) — точка не отвечает!")
        return False

    if stat_result['success']:
        return True

    e = stat_result['error']
    if isinstance(e, OSError) and e.errno in (107, 5, 6, 121):
        logger.warning(f"⚠️ Точка {mount_point} не отвечает (errno={e.errno})")
        return False

    logger.error(f"Ошибка проверки {mount_point}: {e}")
    return False

def force_cleanup_mount(mount_point):
    """
    Принудительно очищает зависшую точку: находит и убивает ВСЕ процессы sshfs,
    затем делает lazy unmount.
    """
    import time
    import signal
    import re

    logger.info(f"🧹 Принудительная очистка {mount_point}...")

    # 1. Находим ВСЕ PID процессов sshfs для этой точки монтирования
    sshfs_pids = []

    try:
        # Используем grep для надёжного поиска (проще и надёжнее чем парсить /proc вручную)
        result = subprocess.run(
            ['pgrep', '-f', f'sshfs.*{re.escape(mount_point)}'],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            sshfs_pids = [int(pid.strip()) for pid in result.stdout.strip().split('\n') if pid.strip()]
            logger.warning(f"💀 Найдено процессов sshfs для {mount_point}: {sshfs_pids}")
    except Exception as e:
        logger.error(f"Ошибка поиска PID через pgrep: {e}")
        # Фоллбэк: ручной парсинг /proc
        try:
            for pid_dir in os.listdir('/proc'):
                if not pid_dir.isdigit():
                    continue
                try:
                    with open(f'/proc/{pid_dir}/cmdline', 'rb') as cmd:  # ⚠️ 'rb' для null-байтов!
                        cmdline = cmd.read().replace(b'\0', b' ').decode('utf-8', errors='replace')
                        if 'sshfs' in cmdline and mount_point in cmdline:
                            sshfs_pids.append(int(pid_dir))
                            logger.warning(f"💀 Найдён процесс (fallback): PID {pid_dir}")
                except:
                    continue
        except Exception as e2:
            logger.error(f"Fallback парсинг /proc не сработал: {e2}")

    # 2. Убиваем ВСЕ найденные процессы (SIGKILL)
    for pid in sshfs_pids:
        try:
            logger.warning(f"💀 Убиваем процесс {pid}...")
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            logger.debug(f"Процесс {pid} уже умер")
        except PermissionError:
            logger.error(f"Нет прав на убийство процесса {pid}")
        except Exception as e:
            logger.error(f"Ошибка при убийстве процесса {pid}: {e}")

    # Даём ядру время на очистку
    if sshfs_pids:
        time.sleep(1)

    # 3. Принудительное размонтирование (Lazy Unmount)
    logger.info(f"🔓 Размонтирование {mount_point}...")

    unmount_success = False

    # Пробуем fusermount
    try:
        result = subprocess.run(
            ['fusermount', '-u', '-z', mount_point],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0:
            logger.info(f"✅ fusermount успешно размонтировал {mount_point}")
            unmount_success = True
        else:
            logger.warning(f"⚠️ fusermount вернул код {result.returncode}: {result.stderr.strip()}")
    except Exception as e:
        logger.warning(f"⚠️ fusermount не сработал: {e}")

    # Если fusermount не сработал — пробуем umount -l
    if not unmount_success:
        try:
            result = subprocess.run(
                ['sudo', 'umount', '-l', mount_point],  # ⚠️ sudo + lazy unmount
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                logger.info(f"✅ umount -l успешно размонтировал {mount_point}")
                unmount_success = True
            else:
                logger.error(f"❌ umount -l вернул код {result.returncode}: {result.stderr.strip()}")
        except Exception as e:
            logger.error(f"❌ umount -l не сработал: {e}")

    # 4. Ждём освобождения точки
    time.sleep(1)

    # 5. Проверяем, что точка действительно очищена
    try:
        os.stat(mount_point)
        logger.warning(f"⚠️ Точка {mount_point} всё ещё доступна после очистки (может быть висяк)")
    except OSError as e:
        if e.errno == 2:  # ENOENT — папки нет (нормально, если не создавали)
            logger.info(f"✅ Точка {mount_point} полностью очищена")
        elif e.errno in (107, 5):  # Всё ещё "бита" — нужно ещё раз попробовать
            logger.warning(f"⚠️ Точка {mount_point} всё ещё 'бита', пробуем ещё раз...")
            return force_cleanup_mount(mount_point)  # Рекурсивная попытка

    return unmount_success

    # 2. Если нашли процесс — убиваем его
    if sshfs_pid:
        logger.warning(f"💀 Найдён зависший процесс sshfs (PID: {sshfs_pid}), убиваем...")
        try:
            os.kill(sshfs_pid, signal.SIGKILL)
            time.sleep(0.5)  # Даём время на смерть
        except ProcessLookupError:
            pass  # Уже умер
        except Exception as e:
            logger.error(f"Не удалось убить процесс {sshfs_pid}: {e}")
    else:
        logger.debug(f"Процесс sshfs для {mount_point} не найден (возможно уже умер)")

    # 3. Принудительное размонтирование (Lazy)
    try:
        subprocess.run(['fusermount', '-u', '-z', mount_point],
                      capture_output=True, timeout=5)
        logger.info(f"✅ Точка {mount_point} размонтирована")
    except Exception as e:
        logger.warning(f"⚠️ fusermount не сработал: {e}")
        # Пробуем альтернативу
        try:
            subprocess.run(['umount', '-l', mount_point],
                          capture_output=True, timeout=5)
            logger.info(f"✅ Точка {mount_point} размонтирована через umount -l")
        except Exception as e2:
            logger.error(f"❌ Не удалось размонтировать: {e2}")
            return False

    # 4. Ждём освобождения точки
    time.sleep(1)
    return True

def is_mounted(mount_point):
    target = Path(mount_point).resolve()
    try:
        with open('/proc/mounts', 'r') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    if Path(parts[1]).resolve() == target:
                        return True
        return False
    except Exception as e:
        logger.error(f"Ошибка проверки {mount_point}: {e}")
        return False

# Размонтирование SSHFS
def force_unmount(mount_point):
    try:
        # Проверяем, смонтирована ли точка
        if not is_mounted(mount_point):
            print(f"Точка монтирования {mount_point} уже размонтирована.")
            return

        # Размонтируем
        subprocess.run(
            ["fusermount", "-u", mount_point],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True
        )
        print(f"Точка монтирования {mount_point} успешно размонтирована.")
    except subprocess.CalledProcessError as e:
        print(f"Ошибка при размонтировании {mount_point}: {e.stderr.decode('utf-8')}")

def safe_ensure_mount_point(mount_point):
    """
    Гарантирует, что точка монтирования доступна для монтирования.
    Если папка существует, но "бита" (broken FUSE mount) — принудительно размонтирует.
    """
    import stat

    try:
        # Проверяем, существует ли путь и является ли он директорией
        st = os.stat(mount_point)
        if stat.S_ISDIR(st.st_mode):
            # Директория существует и валидна — всё ок
            return True
        else:
            # Путь существует, но это не директория (файл, symlink и т.д.)
            logger.warning(f"{mount_point} существует, но не является директорией")
            return False
    except OSError as e:
        # Ошибка при stat() — возможно, "битая" FUSE-точка
        if e.errno in (107, 5, 6):  # ENOTCONN, EIO, ENXIO
            logger.warning(f"{mount_point} — битая точка монтирования (errno={e.errno}), чистим...")
            try:
                # Принудительное размонтирование (lazy)
                subprocess.run(['fusermount', '-u', '-z', mount_point],
                             capture_output=True, check=False)
                # Даём ядро время на очистку
                import time
                time.sleep(0.3)
            except Exception as unmount_err:
                logger.warning(f"Не удалось очистить {mount_point}: {unmount_err}")
            # После очистки можно создавать папку заново
            return False
        else:
            # Другая ошибка — пробрасываем дальше
            raise
    except Exception as e:
        logger.error(f"Неожиданная ошибка проверки {mount_point}: {e}")
        return False

    # Если дошли сюда — папки нет, создаём
    os.makedirs(mount_point, exist_ok=True)
    return True

# Монтирование SSHFS
def mount_sshfs(section):
    config = read_config()
    if section not in config:
        raise HTTPException(status_code=404, detail=f"Соединение {section} не найдено в конфигурации.")

    mount_point = config[section]["mount_point"]
    remote_user = config[section]["remote_user"]
    remote_host = config[section]["remote_host"]
    remote_port = config[section]["remote_port"]
    remote_path = config[section]["remote_path"]
    options = config[section]["options"]

    if is_mounted(mount_point):
        print(f"{mount_point} уже смонтирована.")
        return {"status": "already_mounted", "message": f"{mount_point} уже смонтирована."}

    #os.makedirs(mount_point, exist_ok=True)
    if not safe_ensure_mount_point(mount_point):
        # Если функция вернула False, значит папка была "бита" и очищена,
        # или её не было — создаём заново
        os.makedirs(mount_point, exist_ok=True)
    command = [
        "sudo", "sshfs",
        "-o", f"ServerAliveInterval=60",
        "-o", "reconnect",
        "-o", "StrictHostKeyChecking=no",  # Отключаем проверку ключей хоста
        "-p", remote_port,
        f"{remote_user}@{remote_host}:{remote_path}",
        mount_point,
        "-o", options
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode == 0:
        print(f"{mount_point} успешно смонтирована.")
        return {"status": "success", "message": f"{mount_point} успешно смонтирована."}
    else:
        print(f"Ошибка монтирования {mount_point}: {result.stderr}")
        raise HTTPException(status_code=500, detail=f"Ошибка монтирования: {result.stderr}")

# Очистка при старте
def cleanup_mounts():
    config = read_config()
    for section in config.sections():
        mount_point = config[section]["mount_point"]
        if is_mounted(mount_point):
            print(f"Обнаружена смонтированная точка: {mount_point}")
            force_unmount(mount_point)

@app.on_event("startup")
async def startup_event():
    # Удаляем вызов cleanup_mounts, если он не нужен
    logger.info(f"🔧 Активные соединения при старте: {ACTIVE_MOUNTS}")
    asyncio.create_task(periodic_check())

async def mount_sshfs_async(section):
    """
    Асинхронное монтирование SSHFS с обработкой "битых" точек и повторными попытками.
    """
    config = read_config()
    if section not in config:
        raise HTTPException(status_code=404, detail=f"Соединение {section} не найдено в конфигурации.")

    cfg = config[section]
    mount_point = cfg["mount_point"]
    remote_user = cfg["remote_user"]
    remote_host = cfg["remote_host"]
    remote_port = cfg["remote_port"]
    remote_path = cfg["remote_path"]

    # Надёжные опции по умолчанию
    # Надёжные опции
    base_options = (
        "allow_other,"
        "follow_symlinks,"
        "transform_symlinks,"
        "reconnect,"
        "unreliable_link,"
        "request_timeout=10,"      # Таймаут запроса SFTP
        "connect_timeout=5,"       # Таймаут подключения SSH
        "ServerAliveInterval=10,"  # Ping каждые 10 сек
        "ServerAliveCountMax=3"    # 3 пропущенных пинга = разрыв (30 сек всего)
    )
    user_options = cfg.get("options", "")
    full_options = f"{base_options},{user_options}" if user_options else base_options

    # 🔥 ВАЖНО: Проверяем и очищаем "битую" точку перед монтированием
    try:
        os.stat(mount_point)
        logger.info(f"📁 Точка {mount_point} существует и доступна")
    except OSError as e:
        if e.errno in (107, 5, 6, 121):  # ENOTCONN, EIO, ENXIO, EREMOTEIO
            logger.warning(f"🧹 Обнаружена битая точка {mount_point} (errno={e.errno}), очищаем...")
            force_cleanup_mount(mount_point)
            await asyncio.sleep(0.5)
        elif e.errno == 2:  # ENOENT — папки нет, это нормально
            logger.info(f"📁 Точка {mount_point} не существует, будем создавать")
        else:
            logger.warning(f"⚠️ Неожиданная ошибка stat({mount_point}): errno={e.errno}")

    # Создаём директорию (безопасно, даже если уже существует)
    try:
        os.makedirs(mount_point, exist_ok=True)
        logger.debug(f"📁 Директория {mount_point} готова")
    except Exception as e:
        logger.error(f"❌ Не удалось создать директорию {mount_point}: {e}")
        raise HTTPException(status_code=500, detail=f"Не удалось создать директорию: {e}")

    # Формируем команду sshfs
    command = [
        "sudo", "sshfs",
        "-p", remote_port,
        "-o", f"ServerAliveInterval=15",
        "-o", f"ServerAliveCountMax=5",
        "-o", f"IdentityFile=/root/.ssh/id_rsa",
        "-o", full_options,
        f"{remote_user}@{remote_host}:{remote_path}",
        mount_point
    ]

    logger.info(f"🔗 Монтирование {section}: {' '.join(command)}")

    # Запускаем процесс асинхронно
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await process.communicate()

        if process.returncode == 0:
            # ✅ Успешно — проверяем, что точка действительно доступна
            await asyncio.sleep(0.5)  # Даём FUSE время на инициализацию
            if is_mounted_and_healthy(mount_point):
                logger.info(f"✅ {section} успешно смонтирован в {mount_point}")
                ACTIVE_MOUNTS.add(section)  # Добавляем в отслеживаемые
                return {
                    "status": "success",
                    "message": f"{mount_point} успешно смонтирована",
                    "section": section
                }
            else:
                logger.warning(f"⚠️ {section} смонтирован, но точка не отвечает, пробуем очистить и ещё раз...")
                force_cleanup_mount(mount_point)
                await asyncio.sleep(1)
                # Пробуем ещё один раз (последний)
                return await mount_sshfs_async(section)
        else:
            stderr_text = stderr.decode('utf-8', errors='replace')
            logger.error(f"❌ Ошибка монтирования {section}: {stderr_text}")

            # Проверяем, не является ли ошибка "уже смонтировано"
            if "already mounted" in stderr_text.lower() or "transport endpoint is not connected" in stderr_text.lower():
                logger.warning(f"⚠️ Точка {mount_point} в нестабильном состоянии, пытаемся восстановить...")
                force_cleanup_mount(mount_point)
                await asyncio.sleep(1)
                return await mount_sshfs_async(section)

            raise HTTPException(
                status_code=500,
                detail=f"Ошибка монтирования: {stderr_text}"
            )

    except asyncio.TimeoutError:
        logger.error(f"❌ Таймаут при монтировании {section}")
        raise HTTPException(status_code=500, detail="Таймаут при монтировании")
    except Exception as e:
        logger.error(f"❌ Неожиданная ошибка при монтировании {section}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Неожиданная ошибка: {str(e)}")

async def periodic_check(interval=5):
    logger.info(f"🔄 periodic_check запущена (интервал: {interval} сек)")

    while True:
        try:
            config = read_config()

            for section in config.sections():
                if section not in ACTIVE_MOUNTS:
                    continue

                mount_point = config[section]["mount_point"]

                # ⭐ Эта проверка теперь не зависнет благодаря таймауту
                is_healthy = is_mounted_and_healthy(mount_point, timeout=2)

                if not is_healthy:
                    logger.warning(f"❌ {section} не здоров! Восстановление...")

                    # 1. Чистим (убиваем процесс + unmount)
                    force_cleanup_mount(mount_point)

                    await asyncio.sleep(1)

                    # 2. Монтируем заново
                    try:
                        await mount_sshfs_async(section)
                        logger.info(f"✅ {section} восстановлен")
                    except Exception as e:
                        logger.error(f"❌ Ошибка восстановления {section}: {e}")

        except Exception as e:
            logger.error(f"💥 Ошибка в periodic_check: {e}", exc_info=True)

        await asyncio.sleep(interval)

# API-эндпоинты
@app.get("/connections")
def list_connections():
    config = read_config()
    status = {}
    for section in sorted(config.sections()):
        mount_point = config[section]["mount_point"]
        status[section] = {
            "mount_point": mount_point,
            "mounted": is_mounted(mount_point)
        }
    return status

@app.get("/connections/autocomplete")
def autocomplete_connections(query: str):
    config = read_config()
    matches = [section for section in config.sections() if query.lower() in section.lower()]
    return {"matches": sorted(matches)}

@app.post("/connections/{section}/mount")
def mount_connection(section: str):
    return mount_sshfs(section)

@app.post("/connections/{section}/umount")
def unmount_connection(section: str):
    config = read_config()
    if section not in config:
        raise HTTPException(status_code=404, detail=f"Соединение {section} не найдено в конфигурации.")

    mount_point = config[section]["mount_point"]

    if not is_mounted(mount_point):
        return {"status": "not_mounted", "message": f"{mount_point} не смонтирована."}

    command = ["sudo", "fusermount", "-u", mount_point]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode == 0:
        return {"status": "success", "message": f"{mount_point} успешно размонтирована."}
    else:
        raise HTTPException(status_code=500, detail=f"Ошибка размонтирования: {result.stderr}")

# Главная страница
@app.get("/")
def read_root():
    return {"message": "Перейдите на /static/index.html для доступа к интерфейсу."}

@app.get("/debug/mounts")
def debug_mounts():
    """Возвращает детальную информацию о всех точках монтирования"""
    result = []
    config = read_config()

    for section in config.sections():
        mp = config[section]["mount_point"]
        in_proc_mounts = False
        is_accessible = False
        errno = None

        # Проверка /proc/mounts
        try:
            with open('/proc/mounts', 'r') as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == mp:
                        in_proc_mounts = True
                        break
        except:
            pass

        # Проверка доступности
        try:
            os.stat(mp)
            is_accessible = True
        except OSError as e:
            errno = e.errno

        result.append({
            "section": section,
            "mount_point": mp,
            "in_proc_mounts": in_proc_mounts,
            "is_accessible": is_accessible,
            "errno": errno,
            "in_active_mounts": section in ACTIVE_MOUNTS
        })

    return result