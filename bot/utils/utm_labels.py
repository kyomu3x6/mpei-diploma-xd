"""Static UTM labels for advertising campaigns.

Соглашения:
- ADS_UTM_LABELS — фиксированный набор рекламных UTM-меток (ads01..ads40).
- В агрегированных метриках:
  - конкретные значения из ADS_UTM_LABELS означают фильтрацию по users_new.source_label = value;
  - NULL в БД означает «без UTM-метки» (users_new.source_label IS NULL);
  - строка 'all' означает агрегацию без фильтра по users_new.source_label.
"""

from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession

# Список статических UTM-меток для рекламы.
# Формат выбран как ads01..ads40, чтобы:
# - сохранить читаемый префикс;
# - иметь достаточный диапазон для статической раздачи ссылок.

ADS_UTM_LABELS = {
    "ads01",
    "ads02",
    "ads03",
    "ads04",
    "ads05",
    "ads06",
    "ads07",
    "ads08",
    "ads09",
    "ads10",
    "ads11",
    "ads12",
    "ads13",
    "ads14",
    "ads15",
    "ads16",
    "ads17",
    "ads18",
    "ads19",
    "ads20",
    "ads21",
    "ads22",
    "ads23",
    "ads24",
    "ads25",
    "ads26",
    "ads27",
    "ads28",
    "ads29",
    "ads30",
    "ads31",
    "ads32",
    "ads33",
    "ads34",
    "ads35",
    "ads36",
    "ads37",
    "ads38",
    "ads39",
    "ads40",
    "adsch01",
    "adsch02",
    "adsch03",
    "adsch04",
    "adsch05",
    "adsch06",
    "adsch07",
    "adsch08",
    "adsch09",
    "adsch10",
    "adsch11",
    "adsch12",
    "adsch13",
    "adsch14",
    "adsch15",
    "adsch16",
    "adsch17",
    "adsch18",
    "adsch19",
    "adsch20",
    "adsch21",
    "adsch22",
    "adsch23",
    "adsch24",
    "adsch25",
    "adsch26",
    "adsch27",
    "adsch28",
    "adsch29",
    "adsch30",
    "adsch31",
    "adsch32",
    "adsch33",
    "adsch34",
    "adsch35",
    "adsch36",
    "adsch37",
    "adsch38",
    "adsch39",
    "adsch40",
}

# Специальное значение для агрегации по всем UTM-меткам (без фильтра по source_label).
UTM_LABEL_ALL = "all"


async def get_active_utm_labels(session: AsyncSession) -> list[Optional[str]]:
    """Получить список уникальных source_label из users_new + спец. значения.
    
    Возвращает:
    - UTM_LABEL_ALL ("all") — всегда
    - None (no_utm) — всегда
    - Реальные source_label из таблицы users_new (которые != NULL)
    """
    from sqlalchemy import select
    from database.models import User_new
    
    result = await session.execute(
        select(User_new.source_label).where(
            User_new.source_label.is_not(None)
        ).distinct()
    )
    labels = [row[0] for row in result.fetchall()]
    
    return [UTM_LABEL_ALL, None] + sorted(labels)
