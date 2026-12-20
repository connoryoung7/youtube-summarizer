from youtube_summarizer import db


def test_rerunning_the_schema_upgrades_an_existing_database(connect):
    """`init-db` re-runs schema.sql, which is how existing databases pick up changes."""
    with connect() as conn:
        conn.execute("ALTER TABLE videos ADD COLUMN summarization TEXT")
        conn.execute("DROP INDEX transcripts_fetched_idx")

    with connect() as conn:
        conn.execute(db.SCHEMA_PATH.read_text())

    with connect() as conn:
        columns = conn.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = 'videos'
            """
        ).fetchall()
        index = conn.execute("SELECT to_regclass('transcripts_fetched_idx')").fetchone()
    assert ("summarization",) not in columns
    assert index is not None and index[0] is not None
