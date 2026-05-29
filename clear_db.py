"""Скрипт для безопасной очистки локальной БД перед тестированием."""

import asyncio
from sqlalchemy import text
from database.engine import get_session
from bot.utils.logger import logger


async def clear_database():
    """
    Очищает все таблицы БД, сохраняя структуру.
    
    ВНИМАНИЕ: Это удалит ВСЕ данные из локальной БД!
    """
    
    # Таблицы для очистки (в правильном порядке с учётом зависимостей)
    tables = [
        # Основные таблицы с данными пользователей
        "tasks",
        "onboarding_reminders",
        "users_reg",
        "groups",
        "users_group",
        "users_new",
        "group_message_chunks",
        "messages",
        "scheduled_broadcasts",
        
        # Метрики (Grafana)
        "task_metric_events",
        "user_daily_metrics",
        "chat_daily_metrics",
        "product_metrics_daily",
        "funnel_events",
        "llm_timing_logs",
        
        # Служебные
        "campaigns",
    ]
    
    logger.info("🧹 Начинаю очистку БД...")
    logger.warning("⚠️  ЭТО УДАЛИТ ВСЕ ДАННЫЕ ИЗ ЛОКАЛЬНОЙ БД!")
    
    try:
        async with get_session() as session:
            # Отключаем проверки внешних ключей
            await session.execute(text("SET session_replication_role = 'replica';"))
            
            cleared_count = 0
            for table in tables:
                try:
                    # Проверяем существует ли таблица
                    result = await session.execute(
                        text(f"SELECT to_regclass('public.{table}');")
                    )
                    if result.scalar() is None:
                        logger.info(f"  ⏭️  Таблица {table} не существует, пропускаю")
                        continue
                    
                    # Очищаем таблицу
                    await session.execute(text(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE;"))
                    cleared_count += 1
                    logger.info(f"  ✅ Очищена таблица: {table}")
                    
                except Exception as e:
                    logger.warning(f"  ⚠️  Ошибка при очистке {table}: {e}")
            
            # Включаем проверки обратно
            await session.execute(text("SET session_replication_role = 'origin';"))
            
            await session.commit()
            
        logger.info(f"\n✅ Очистка завершена! Очищено таблиц: {cleared_count}/{len(tables)}")
        logger.info("📊 Grafana: Метрики удалены, дашборды остались")
        logger.info("🎯 БД готова к тестированию!")
        
    except Exception as e:
        logger.error(f"❌ Ошибка при очистке БД: {e}")
        raise


async def check_database_empty():
    """Проверяет, что БД действительно пуста."""
    
    logger.info("\n🔍 Проверка результатов очистки...")
    
    async with get_session() as session:
        # Проверяем tasks
        result = await session.execute(text("SELECT COUNT(*) FROM tasks;"))
        tasks_count = result.scalar()
        
        # Проверяем users_reg
        result = await session.execute(text("SELECT COUNT(*) FROM users_reg;"))
        users_count = result.scalar()
        
        # Проверяем groups
        result = await session.execute(text("SELECT COUNT(*) FROM groups;"))
        groups_count = result.scalar()
        
        logger.info(f"  📋 Задач в БД: {tasks_count}")
        logger.info(f"  👤 Пользователей в БД: {users_count}")
        logger.info(f"  👥 Групп в БД: {groups_count}")
        
        if tasks_count == 0 and users_count == 0 and groups_count == 0:
            logger.info("  ✅ БД полностью очищена!")
        else:
            logger.warning("  ⚠️  В БД остались данные!")


if __name__ == "__main__":
    print("=" * 60)
    print("🧹 ОЧИСТКА ЛОКАЛЬНОЙ БД ДЛЯ ТЕСТИРОВАНИЯ")
    print("=" * 60)
    print()
    print("⚠️  ВНИМАНИЕ: Это удалит ВСЕ данные из БД!")
    print("⚠️  Убедитесь, что:")
    print("    1. Вы работаете с ЛОКАЛЬНОЙ БД")
    print("    2. Боевой бот использует ДРУГУЮ БД на сервере")
    print("    3. У вас есть резервная копия (если нужна)")
    print()
    
    confirm = input("Продолжить? (введите 'да' для подтверждения): ")
    
    if confirm.lower() in ['да', 'yes', 'y']:
        print("\n🚀 Начинаю очистку...\n")
        asyncio.run(clear_database())
        asyncio.run(check_database_empty())
        print("\n✅ Готово! Можете запускать бота для тестирования.")
    else:
        print("\n❌ Очистка отменена.")
