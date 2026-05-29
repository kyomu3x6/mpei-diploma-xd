#!/usr/bin/env python3
"""Скрипт для сбора пар message-router_reasoning из таблицы messages 
где action = 'create_task'."""

import json
import csv
from datetime import datetime
from typing import List, Tuple, Optional
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session


DATABASE_URL = "postgresql://postgres:XZhAeLKjFVaCEKrHTVjXjbFXlsNtWfzv@trolley.proxy.rlwy.net:30814/railway"


def create_database_session():
    """Создает сессию SQLAlchemy для работы с базой данных."""
    try:
        # Используем синхронный движок для скрипта
        engine = create_engine(DATABASE_URL, echo=False)
        session = Session(engine)
        print("✓ Успешное подключение к базе данных")
        return session, engine
    except Exception as e:
        print(f"✗ Ошибка подключения к базе данных: {e}")
        raise


def collect_create_task_pairs(session: Session) -> List[Tuple[Optional[str], Optional[str]]]:
    """Собирает пары (message, router_reasoning) где action = 'create_task'.
    
    Args:
        session: SQLAlchemy сессия
    
    Returns:
        Список кортежей (message, router_reasoning)
    """
    query = text("""
        SELECT message, router_reasoning
        FROM messages
        WHERE action = 'create_task'
        ORDER BY date DESC;
    """)
    
    try:
        result = session.execute(query)
        rows = result.fetchall()
        print(f"✓ Найдено записей: {len(rows)}")
        return rows
    except Exception as e:
        print(f"✗ Ошибка выполнения запроса: {e}")
        raise


def save_to_json(data: List[Tuple[Optional[str], Optional[str]]], filename: str = None) -> str:
    """Сохраняет данные в JSON файл.
    
    Args:
        data: Список кортежей (message, router_reasoning)
        filename: Имя файла (если None, генерируется автоматически)
    
    Returns:
        Путь к сохраненному файлу
    """
    if filename is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"create_task_pairs_{timestamp}.json"
    
    # Преобразуем кортежи в словари для JSON
    json_data = [
        {
            "message": message,
            "router_reasoning": router_reasoning
        }
        for message, router_reasoning in data
    ]
    
    # Создаем папку analytics, если её нет
    analytics_dir = Path("analytics")
    analytics_dir.mkdir(exist_ok=True)
    
    filepath = analytics_dir / filename
    
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(json_data, f, ensure_ascii=False, indent=2)
    
    print(f"✓ Данные сохранены в файл: {filepath}")
    return str(filepath)


def save_to_csv(data: List[Tuple[Optional[str], Optional[str]]], filename: str = None) -> str:
    """Сохраняет данные в CSV файл.
    
    Args:
        data: Список кортежей (message, router_reasoning)
        filename: Имя файла (если None, генерируется автоматически)
    
    Returns:
        Путь к сохраненному файлу
    """
    if filename is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"create_task_pairs_{timestamp}.csv"
    
    # Создаем папку analytics, если её нет
    analytics_dir = Path("analytics")
    analytics_dir.mkdir(exist_ok=True)
    
    filepath = analytics_dir / filename
    
    with open(filepath, 'w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(["message", "router_reasoning"])
        
        for message, router_reasoning in data:
            writer.writerow([message, router_reasoning])
    
    print(f"✓ Данные сохранены в файл: {filepath}")
    return str(filepath)


def print_statistics(data: List[Tuple[Optional[str], Optional[str]]]) -> None:
    """Выводит статистику по собранным данным."""
    total = len(data)
    if total == 0:
        print("\n⚠ Нет данных для статистики\n")
        return
    
    with_message = sum(1 for msg, _ in data if msg)
    with_reasoning = sum(1 for _, reason in data if reason)
    with_both = sum(1 for msg, reason in data if msg and reason)
    
    print("\n" + "="*50)
    print("СТАТИСТИКА")
    print("="*50)
    print(f"Всего записей: {total}")
    print(f"С сообщением (message): {with_message} ({with_message/total*100:.1f}%)")
    print(f"С объяснением (router_reasoning): {with_reasoning} ({with_reasoning/total*100:.1f}%)")
    print(f"С обоими полями: {with_both} ({with_both/total*100:.1f}%)")
    print("="*50 + "\n")


def main():
    """Основная функция."""
    print("Запуск сбора данных...")
    print(f"Время запуска: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
    
    session = None
    engine = None
    try:
        # Подключение к базе данных
        session, engine = create_database_session()
        
        # Сбор данных
        data = collect_create_task_pairs(session)
        
        if not data:
            print("⚠ Данные не найдены")
            return
        
        # Вывод статистики
        print_statistics(data)
        
        # Сохранение в JSON
        json_file = save_to_json(data)
        
        # Сохранение в CSV
        csv_file = save_to_csv(data)
        
        print(f"\n✓ Сбор данных завершен успешно!")
        print(f"  JSON: {json_file}")
        print(f"  CSV: {csv_file}")
        
    except Exception as e:
        print(f"\n✗ Критическая ошибка: {e}")
        raise
    finally:
        if session:
            session.close()
        if engine:
            engine.dispose()
        print("✓ Соединение с базой данных закрыто")


if __name__ == "__main__":
    main()
