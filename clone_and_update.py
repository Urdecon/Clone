# clone_and_update_fixed.py
import os
import logging
import psycopg2
from psycopg2 import sql
from dotenv import load_dotenv

# Cargar variables del .env
load_dotenv()

# Configuracion de logs
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# Config DB
PG_HOST = os.getenv("PG_HOST")
PG_PORT = os.getenv("PG_PORT")
PG_USER = os.getenv("PG_USER")
PG_PASSWORD = os.getenv("PG_PASSWORD")
PG_DATABASE = os.getenv("PG_DATABASE")
PG_COPY_DATABASE = os.getenv("PG_COPY_DATABASE")

# Nuevos valores
NEW_COMPANY_ID = os.getenv("NEW_COMPANY_ID")
NEW_COMPANY_NAME = os.getenv("NEW_COMPANY_NAME")

# Columnas a multiplicar
COLUMNS_TO_SCALE = [
    "coste_bc_a_origen",
    "coste_pendiente",
    "coste_qwark",
    "certificacion_a_origen",
    "certificacion_pendiente",
    "resto_produccion"
]

# Tablas a excluir por campo
EXCLUDE_COMPANY_ID = {"qwark_coste_docs"}
EXCLUDE_COMPANY_NAME = {"seguimiento_produccion", "resource_ledger_entries", "facturas"}

# Tabla con PK antigua a eliminar
PK_DROP_TARGET = ("snapshot", "resumen_seguimiento")


def terminate_connections(database_name: str):
    with psycopg2.connect(dbname="postgres", user=PG_USER, password=PG_PASSWORD, host=PG_HOST, port=PG_PORT) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
            """, (database_name,))
            logging.info("Conexiones a '%s' terminadas.", database_name)


def recreate_database():
    conn = psycopg2.connect(dbname="postgres", user=PG_USER, password=PG_PASSWORD, host=PG_HOST, port=PG_PORT)
    conn.set_session(autocommit=True)
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (PG_COPY_DATABASE,))
        if cur.fetchone():
            logging.info("Eliminando base de datos existente '%s'...", PG_COPY_DATABASE)
            terminate_connections(PG_COPY_DATABASE)
            cur.execute(sql.SQL("DROP DATABASE {};" ).format(sql.Identifier(PG_COPY_DATABASE)))
        logging.info("Clonando base '%s' como '%s'...", PG_DATABASE, PG_COPY_DATABASE)
        terminate_connections(PG_DATABASE)
        cur.execute(
            sql.SQL("CREATE DATABASE {} WITH TEMPLATE {} OWNER {};" ).format(
                sql.Identifier(PG_COPY_DATABASE),
                sql.Identifier(PG_DATABASE),
                sql.Identifier(PG_USER),
            )
        )
    conn.close()


def drop_primary_key_if_needed(conn):
    schema, table = PK_DROP_TARGET
    with conn.cursor() as cur:
        try:
            logging.info("Eliminando la PK en %s.%s...", schema, table)
            cur.execute(
                sql.SQL("""
                    ALTER TABLE {}.{}
                    DROP CONSTRAINT IF EXISTS resumen_seguimiento_pk;
                """).format(sql.Identifier(schema), sql.Identifier(table))
            )
            logging.info("PK eliminada correctamente en %s.%s", schema, table)
        except Exception as e:
            logging.warning("No se pudo eliminar la PK en %s.%s: %s", schema, table, e)


def update_fields():
    with psycopg2.connect(dbname=PG_COPY_DATABASE, user=PG_USER, password=PG_PASSWORD, host=PG_HOST, port=PG_PORT) as conn:
        drop_primary_key_if_needed(conn)

        with conn.cursor() as cur:
            cur.execute("""
                SELECT table_schema, table_name FROM information_schema.columns
                WHERE column_name IN ('company_id', 'company_name')
                AND table_schema NOT IN ('pg_catalog', 'information_schema')
                GROUP BY table_schema, table_name
            """)
            tables = cur.fetchall()

            for schema, table in tables:
                try:
                    cur.execute("SAVEPOINT before_update")

                    # Añadir columnas nuevas
                    cur.execute(
                        sql.SQL("""
                            ALTER TABLE {}.{} 
                            ADD COLUMN IF NOT EXISTS company_id_2 TEXT,
                            ADD COLUMN IF NOT EXISTS empresa_2 TEXT;
                        """).format(sql.Identifier(schema), sql.Identifier(table))
                    )

                    # Rellenar columnas nuevas
                    cur.execute(
                        sql.SQL("""
                            UPDATE {}.{} SET
                                company_id_2 = %s,
                                empresa_2 = %s
                        """).format(sql.Identifier(schema), sql.Identifier(table)),
                        [NEW_COMPANY_ID, NEW_COMPANY_NAME]
                    )

                    logging.info("Añadidas y actualizadas columnas company_id_2 y empresa_2 en %s.%s", schema, table)

                    cur.execute("RELEASE SAVEPOINT before_update")

                except Exception as e:
                    cur.execute("ROLLBACK TO SAVEPOINT before_update")
                    logging.warning("Error actualizando %s.%s: %s", schema, table, e)

            # Procesar porcentajes dinámicos desde .env (coincidencia exacta por empresa)
            for key, val in os.environ.items():
                if key.startswith("UTE_"):
                    empresa_nombre = key[4:].replace("_", " ").strip()
                    try:
                        pct = float(val)
                        assignments = ", ".join([f"{col} = {col} * %s" for col in COLUMNS_TO_SCALE])
                        query = f"""
                            UPDATE snapshot.resumen_seguimiento
                            SET {assignments}
                            WHERE company_name = %s
                        """
                        cur.execute(query, [pct] * len(COLUMNS_TO_SCALE) + [empresa_nombre])
                        logging.info("Empresa '%s' actualizada con %%s=%.2f", empresa_nombre, pct)
                        logging.info("Filas afectadas: %d", cur.rowcount)
                    except Exception as e:
                        logging.warning("Error aplicando porcentaje para %s: %s", empresa_nombre, e)

            # Procesar porcentajes por project_no exacto
            for key, val in os.environ.items():
                if key.startswith("PROY_"):
                    project_no = key[5:].strip()
                    try:
                        pct = float(val)
                        assignments = ", ".join([f"{col} = {col} * %s" for col in COLUMNS_TO_SCALE])
                        query = f"""
                            UPDATE snapshot.resumen_seguimiento
                            SET {assignments}
                            WHERE project_no = %s
                        """
                        cur.execute(query, [pct] * len(COLUMNS_TO_SCALE) + [project_no])
                        logging.info("Project_no '%s' actualizado con %%s=%.2f", project_no, pct)
                        logging.info("Filas afectadas: %d", cur.rowcount)
                    except Exception as e:
                        logging.warning("Error aplicando porcentaje para %s: %s", project_no, e)


if __name__ == "__main__":
    recreate_database()
    update_fields()
    logging.info("Proceso completado correctamente.")
