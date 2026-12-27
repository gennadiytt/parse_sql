import re
import sys
import psycopg2

# Путь к файлу с текстом функции
file_path = 'function_body.sql'  # ЗАМЕНИТЕ НА ПУТЬ К ВАШЕМУ ФАЙЛУ

# Параметры подключения к БД (для проверки существования таблиц)
DB_CONFIG = {
    'dbname': 'your_db',
    'user': 'your_user',
    'password': 'your_pwd',
    'host': 'localhost',
    'port': 5432
}

# 1. Читаем текст функции из файла
try:
    with open(file_path, 'r', encoding='utf-8') as f:
        func_body = f.read()
except FileNotFoundError:
    print(f"Ошибка: файл {file_path} не найден")
    sys.exit(1)
except Exception as e:
    print(f"Ошибка при чтении файла: {e}")
    sys.exit(1)

# 2. Улучшенный паттерн
pattern = r"""
    (?:FROM|JOIN|INTO|UPDATE|TRUNCATE|,)\s+
    (?:"?([a-zA-Z_][\w]*)"?\.?)?      # Опциональная схема
    ("?([a-zA-Z_][\w]*)"?)            # Имя таблицы
    (?!\s+AS\s*\()                     # НЕ CTE
    (?!\s*\()                          # НЕ подзапрос
    (?:\s+(?:AS\s+)?([a-zA-Z_][\w]*))? # Опциональный алиас
    (?!\s*\()                          # После алиаса не подзапрос
    |
    DELETE\s+FROM\s+
    (?:"?([a-zA-Z_][\w]*)"?\.?)?
    ("?([a-zA-Z_][\w]*)"?)
    (?!\s+AS\s*\()
    (?!\s*\()
    (?:\s+(?:AS\s+)?([a-zA-Z_][\w]*))?
    (?!\s*\()
"""

matches = re.finditer(pattern, func_body, re.IGNORECASE | re.VERBOSE)

# Расширенный список ключевых слов SQL
sql_keywords = {
    'SELECT', 'WHERE', 'SET', 'VALUES', 'DUAL', 'AS', 'WITH',
    'UNION', 'INTERSECT', 'EXCEPT', 'GROUP', 'ORDER', 'HAVING',
    'LIMIT', 'OFFSET', 'FETCH', 'CASE', 'WHEN', 'THEN', 'ELSE',
    'END', 'AND', 'OR', 'NOT', 'IN', 'EXISTS', 'BETWEEN', 'LIKE',
    'IS', 'NULL', 'TRUE', 'FALSE', 'LATERAL', 'RECURSIVE'
}

# 3. Собираем уникальные таблицы (schema, table)
tables_raw = set()
for match in matches:
    if match.group(1) or match.group(2):
        schema = match.group(1)
        table = match.group(2)
    else:
        schema = match.group(4)
        table = match.group(5)
    
    # Убираем кавычки
    if table:
        table = table.strip('"')
    if schema:
        schema = schema.strip('"')
    
    # Фильтруем ключевые слова SQL
    if table and table.upper() not in sql_keywords:
        # Проверка на SELECT-список (alias.column)
        if schema:
            next_pos = match.end()
            next_chars = func_body[next_pos:next_pos+20].lstrip()
            if next_chars.startswith(','):
                continue  # Это колонка, пропускаем
        
        tables_raw.add((schema.lower() if schema else None, table.lower()))

# 4. Подключаемся к БД и проверяем существование через pg_class + pg_namespace
existing_tables = []
missing_tables = []
ambiguous_tables = []  # Таблицы без схемы, которые есть в нескольких схемах search_path

try:
    conn = psycopg2.connect(**DB_CONFIG)
    cur = conn.cursor()
    
    # Получаем search_path для таблиц без явной схемы
    cur.execute("SHOW search_path;")
    search_path_raw = cur.fetchone()[0]
    # Парсим search_path: "$user", public -> ['$user', 'public']
    search_path = [s.strip().replace('"', '') for s in search_path_raw.split(',')]
    # Заменяем $user на текущего пользователя
    cur.execute("SELECT current_user;")
    current_user = cur.fetchone()[0]
    search_path = [current_user if s == '$user' else s for s in search_path]
    
    for schema, table in tables_raw:
        if schema:
            # Таблица с явной схемой - проверяем точно
            cur.execute("""
                SELECT n.nspname, c.relname, 
                       CASE c.relkind 
                           WHEN 'r' THEN 'table'
                           WHEN 'p' THEN 'partitioned_table'
                           WHEN 'v' THEN 'view'
                           WHEN 'm' THEN 'materialized_view'
                           WHEN 'f' THEN 'foreign_table'
                       END AS obj_type
                FROM pg_class c
                JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE n.nspname = %s AND c.relname = %s
                  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
            """, (schema, table))
            rows = cur.fetchall()
            
            if rows:
                for row in rows:
                    existing_tables.append({
                        'schema': row[0],
                        'table': row[1],
                        'type': row[2],
                        'source': f"{schema}.{table}"
                    })
            else:
                missing_tables.append(f"{schema}.{table}")
        else:
            # Таблица без схемы - ищем в search_path по порядку
            cur.execute("""
                SELECT n.nspname, c.relname,
                       CASE c.relkind 
                           WHEN 'r' THEN 'table'
                           WHEN 'p' THEN 'partitioned_table'
                           WHEN 'v' THEN 'view'
                           WHEN 'm' THEN 'materialized_view'
                           WHEN 'f' THEN 'foreign_table'
                       END AS obj_type
                FROM pg_class c
                JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE c.relname = %s
                  AND n.nspname = ANY(%s)
                  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                ORDER BY array_position(%s::text[], n.nspname)
            """, (table, search_path, search_path))
            rows = cur.fetchall()
            
            if rows:
                # Берём первый найденный (согласно search_path)
                row = rows[0]
                existing_tables.append({
                    'schema': row[0],
                    'table': row[1],
                    'type': row[2],
                    'source': table
                })
                if len(rows) > 1:
                    # Таблица существует в нескольких схемах - помечаем как неоднозначную
                    ambiguous_tables.append({
                        'table': table,
                        'found_in': [f"{r[0]}.{r[1]}" for r in rows]
                    })
            else:
                missing_tables.append(table)
    
    cur.close()
    conn.close()

except psycopg2.Error as e:
    print(f"Ошибка подключения к БД: {e}")
    print("Вывожу все найденные таблицы без проверки существования:\n")
    for schema, table in sorted(tables_raw, key=lambda x: (x[0] or '', x[1])):
        full_name = f"{schema}.{table}" if schema else table
        print(f" - {full_name}")
    sys.exit(1)

# 5. Выводим результаты
print("=" * 60)
print("✅ СУЩЕСТВУЮЩИЕ ОБЪЕКТЫ (подтверждены в pg_class):")
print("=" * 60)
for t in sorted(existing_tables, key=lambda x: (x['schema'], x['table'])):
    print(f"  [{t['type']:20s}] {t['schema']}.{t['table']}")

if ambiguous_tables:
    print("\n" + "=" * 60)
    print("⚠️  НЕОДНОЗНАЧНЫЕ (есть в нескольких схемах search_path):")
    print("=" * 60)
    for t in ambiguous_tables:
        print(f"  {t['table']} -> найдена в: {', '.join(t['found_in'])}")

if missing_tables:
    print("\n" + "=" * 60)
    print("❌ НЕ НАЙДЕНЫ В БД (возможно CTE, переменные или опечатки):")
    print("=" * 60)
    for t in sorted(missing_tables):
        print(f"  - {t}")

print("\n" + "=" * 60)
print(f"ИТОГО: найдено {len(existing_tables)} существующих, {len(missing_tables)} не найдено")
print("=" * 60)