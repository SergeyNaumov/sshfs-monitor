import subprocess
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from configparser import ConfigParser
import os
import asyncio
from datetime import datetime
import logging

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

# Проверка, смонтирована ли точка
def is_mounted(mount_point):
    try:
        result = subprocess.run(
            ["mount"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        return mount_point in result.stdout
    except Exception as e:
        print(f"Ошибка при проверке состояния монтирования: {e}")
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
    asyncio.create_task(periodic_check())

async def periodic_check(interval=5):
    """Фоновая задача: проверка и авто-восстановление соединений"""
    logger.info(f"🔄 periodic_check ЗАПУЩЕНА (интервал: {interval} сек)")

    cycle_num = 0
    while True:
        cycle_num += 1
        try:
            logger.debug(f"🔁 Цикл #{cycle_num} начался в {datetime.now().strftime('%H:%M:%S')}")

            config = read_config()
            sections = config.sections()
            logger.debug(f"📋 Найдено секций в конфиге: {len(sections)}, активных в памяти: {len(ACTIVE_MOUNTS)}")

            if not sections:
                logger.warning("⚠️ Конфиг пуст или не прочитан!")

            for section in sections:
                logger.debug(f"  🔍 Обработка секции: {section} (active={section in ACTIVE_MOUNTS})")

                # Пропускаем, если соединение не должно быть активным
                if section not in ACTIVE_MOUNTS:
                    logger.debug(f"    ⏭️ Пропуск {section} (не в ACTIVE_MOUNTS)")
                    continue

                mount_point = config[section]["mount_point"]
                remote_host = config[section]["remote_host"]

                is_mounted_now = is_mounted(mount_point)
                logger.debug(f"    📦 {mount_point} смонтирован: {is_mounted_now}")

                # Если должно быть смонтировано, но нет — восстанавливаем
                if not is_mounted_now:
                    logger.warning(f"❌ {section} не смонтирован! Пробуем восстановить...")
                    try:
                        force_unmount(mount_point)
                        await mount_sshfs_async(section)
                        logger.info(f"✅ {section} восстановлен успешно")
                    except Exception as e:
                        logger.error(f"💥 Не удалось восстановить {section}: {e}", exc_info=True)
                    continue

                # Если смонтировано — проверяем доступность хоста
                try:
                    logger.debug(f"    🏓 Пинг {remote_host}...")
                    proc = await asyncio.create_subprocess_exec(
                        'ping', '-c', '1', '-W', '2', remote_host,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL
                    )
                    await proc.wait()

                    if proc.returncode != 0:
                        logger.warning(f"⚠️ Пинг {remote_host} НЕ прошел (код: {proc.returncode})")
                    else:
                        logger.debug(f"    ✅ Пинг {section} OK")

                except FileNotFoundError:
                    logger.warning("⚠️ Команда ping не найдена")
                except Exception as e:
                    logger.error(f"💥 Ошибка при пинге {section}: {e}", exc_info=True)

            # 🎯 ВАЖНО: явный лог ПОСЛЕ цикла, ДО сна
            #logger.info(f"✨ Цикл #{cycle_num} завершен в {datetime.now().strftime('%H:%M:%S')}, ждем {interval} сек...")

        except Exception as e:
            logger.error(f"💥 КРИТИЧЕСКАЯ ошибка в periodic_check: {e}", exc_info=True)

        # 🎯 Ждем перед следующей итерацией
        await asyncio.sleep(interval)
        logger.debug(f"⏰ Проснулись после сна, начинаем цикл #{cycle_num + 1}")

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