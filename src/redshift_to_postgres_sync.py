import json
import os
import logging
import boto3
import psycopg2
import redshift_connector

# Configure logging for CloudWatch
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Also log to stdout for local testing
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    logger.addHandler(handler)


def get_secret(secret_name):
    """Get secret from AWS Secrets Manager"""
    region = os.environ.get('AWS_REGION', 'eu-central-1')
    client = boto3.client('secretsmanager', region_name=region)
    response = client.get_secret_value(SecretId=secret_name)
    return json.loads(response['SecretString'])


def get_redshift_conn():
    """Connect to Redshift using password authentication from Secrets Manager"""
    # Get credentials from Secrets Manager
    secret_name = os.environ.get('REDSHIFT_SECRET', 'redshift/credentials')
    try:
        logger.info(f"Fetching Redshift credentials from secret: {secret_name}")
        secret = get_secret(secret_name)
        username = secret.get('username')
        password = secret.get('password')
        if not username or not password:
            raise ValueError(f"Secret '{secret_name}' missing 'username' or 'password' key")
    except Exception as e:
        raise ValueError(f"Failed to get Redshift credentials from Secrets Manager: {e}")

    # Host from env var (required)
    host = os.environ.get('REDSHIFT_HOST')
    if not host:
        raise ValueError("REDSHIFT_HOST environment variable is required")

    port = int(os.environ.get('REDSHIFT_PORT', '5439'))
    database = os.environ.get('REDSHIFT_DATABASE', 'main')

    logger.info(f"Connecting to Redshift at {host}:{port}/{database} as {username}")

    return redshift_connector.connect(
        host=host,
        port=port,
        database=database,
        user=username,
        password=password,
        ssl=True
    )


def parse_database_url(database_url):
    """Parse a DATABASE_URL and extract connection parameters"""
    # Format: postgresql://user:password@host:port/database
    from urllib.parse import urlparse
    parsed = urlparse(database_url)
    return {
        'host': parsed.hostname,
        'port': parsed.port or 5432,
        'database': parsed.path.lstrip('/'),
        'user': parsed.username,
        'password': parsed.password
    }


def get_postgres_conn():
    """Connect to Postgres checkout optimization using DATABASE_URL from Secrets Manager"""
    # Default secret name, can be overridden via env var
    secret_name = os.environ.get('POSTGRES_SECRET', 'applications/production/checkout-optimization')

    try:
        logger.info(f"Fetching Postgres credentials from secret: {secret_name}")
        secret = get_secret(secret_name)
        logger.info(f"Secret keys available: {list(secret.keys())}")

        # Parse DATABASE_URL from secret
        if 'DATABASE_URL' not in secret:
            raise ValueError(f"Secret '{secret_name}' does not contain 'DATABASE_URL' key")

        db_params = parse_database_url(secret['DATABASE_URL'])
        logger.info(f"Connecting to Postgres at {db_params['host']}:{db_params['port']}/{db_params['database']}")

        return psycopg2.connect(
            host=db_params['host'],
            port=db_params['port'],
            database=db_params['database'],
            user=db_params['user'],
            password=db_params['password']
        )
    except Exception as e:
        raise ValueError(f"Failed to get Postgres credentials from Secrets Manager: {e}")


def sync_table(rs_cursor, pg_conn, source_table, target_table, columns, primary_key_columns, source_schema='events', target_schema='public'):
    """
    Sync a single table from Redshift to Postgres using truncate-and-load.

    Truncates the target table and reloads all rows from the source.
    This avoids data discrepancies caused by composite key mismatches (e.g. warmUp changes).
    """
    col_select = ', '.join([f'"{col}"' for col in columns])
    query = f"SELECT {col_select} FROM {source_schema}.{source_table}"
    logger.info(f"Executing Redshift query: {query}")
    rs_cursor.execute(query)
    rows = rs_cursor.fetchall()

    # Log sample data for debugging
    if rows:
        logger.info(f"Sample row from {source_table}: {rows[0]}")
        # Log date range if 'date' column exists
        if 'date' in columns:
            date_idx = columns.index('date')
            dates = [row[date_idx] for row in rows if row[date_idx]]
            if dates:
                logger.info(f"Date range in {source_table}: {min(dates)} to {max(dates)}")

    if not rows:
        logger.info(f"{source_table} -> {target_table}: No data to sync")
        return 0

    pg_cursor = pg_conn.cursor()

    # Truncate target table before loading
    truncate_sql = f'TRUNCATE TABLE {target_schema}."{target_table}"'
    logger.info(f"Truncating {target_schema}.{target_table}")
    pg_cursor.execute(truncate_sql)

    # Build insert SQL
    placeholders = ', '.join(['%s'] * len(columns))
    col_names = ', '.join([f'"{col}"' for col in columns])

    insert_sql = f'''
        INSERT INTO {target_schema}."{target_table}" ({col_names})
        VALUES ({placeholders})
    '''

    # Convert rows to appropriate types for Postgres
    rows_converted = [tuple(str(v) if v is not None else None for v in row) for row in rows]

    # Use execute_batch for better performance (if available) or executemany
    try:
        from psycopg2.extras import execute_batch
        execute_batch(pg_cursor, insert_sql, rows_converted, page_size=1000)
    except ImportError:
        pg_cursor.executemany(insert_sql, rows_converted)

    pg_conn.commit()

    logger.info(f"{source_table} -> {target_table}: Truncated and loaded {len(rows)} rows")
    return len(rows)


def handler(event, context):
    """Lambda handler - sync Redshift tables to Postgres"""
    logger.info("Starting Redshift to Postgres sync...")

    # Source schema in Redshift (dbt marts)
    source_schema = os.environ.get('SOURCE_SCHEMA', 'events')
    # Target schema in Postgres
    target_schema = os.environ.get('TARGET_SCHEMA', 'public')

    # Tables to sync: (source_table, target_table, columns, primary_key_columns)
    # Column names in camelCase to match Postgres schema
    tables = [
        (
            'aggregated_performance_metrics_daily',
            'AggregatedPerformanceMetricsDaily',
            ['shopDomain', 'date', 'variation', 'variationLabel', 'warmUp',
             'totalSessions', 'orderCount', 'totalRevenue', 'totalNetRevenue',
             'totalCm1', 'totalCm2', 'cm2UpliftAbsolute', 'currency', 'createdAt', 'updatedAt'],
            ['shopDomain', 'date', 'variation', 'warmUp']  # Primary key
        ),
        (
            'lever_traffic_daily',
            'LeverTrafficDaily',
            ['shopDomain', 'leverName', 'date', 'variation', 'variantName', 'warmUp',
             'assignmentCount', 'totalAssignments', 'createdAt'],
            ['shopDomain', 'leverName', 'date', 'variantName', 'warmUp']  # Primary key
        )
    ]

    # Connect to Redshift
    logger.info("Connecting to Redshift...")
    rs_conn = get_redshift_conn()
    rs_cursor = rs_conn.cursor()
    logger.info("Redshift connected")

    # Connect to Postgres
    logger.info("Connecting to Postgres...")
    pg_conn = get_postgres_conn()
    logger.info("Postgres connected")

    # Sync tables
    results = {}
    total_rows = 0
    for source_table, target_table, columns, primary_key_columns in tables:
        try:
            count = sync_table(rs_cursor, pg_conn, source_table, target_table, columns, primary_key_columns, source_schema=source_schema, target_schema=target_schema)
            results[target_table] = {'status': 'success', 'rows': count}
            total_rows += count
        except Exception as e:
            logger.error(f"Error syncing {source_table} -> {target_table}: {str(e)}", exc_info=True)
            results[target_table] = {'status': 'error', 'error': str(e)}

    # Cleanup
    rs_conn.close()
    pg_conn.close()

    logger.info(f"Sync complete. Total rows: {total_rows}")

    return {
        'statusCode': 200,
        'body': json.dumps({
            'message': f'Synced {total_rows} total rows',
            'results': results
        })
    }