"""文件行的第一个不可变结构步骤。K0 持事务并盖章，此处不登记任何业务域。"""

DDL = (
    """CREATE TABLE fr_schema(
        step INTEGER PRIMARY KEY CHECK(step>0), fingerprint TEXT NOT NULL)""",
    """CREATE TABLE fr_namespace(
        id INTEGER PRIMARY KEY, physical_owner TEXT NOT NULL, workspace TEXT NOT NULL,
        incarnation TEXT NOT NULL, domain TEXT NOT NULL, epoch TEXT NOT NULL,
        last_birth INTEGER NOT NULL DEFAULT 0 CHECK(last_birth>=0),
        UNIQUE(physical_owner,workspace,incarnation,domain,epoch))""",
    # 单键只留一个权威头；改写不挪动首次发表位置，删除保留键和来源签名。
    """CREATE TABLE fr_entity(
        ns INTEGER NOT NULL REFERENCES fr_namespace(id), canonical_key TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision>0), birth INTEGER NOT NULL CHECK(birth>0),
        deleted INTEGER NOT NULL CHECK(deleted IN (0,1)), source_signature BLOB,
        value BLOB, committed_token TEXT, PRIMARY KEY(ns,canonical_key), UNIQUE(ns,birth),
        CHECK((deleted=0 AND typeof(value)='blob' AND typeof(source_signature)='blob'
               AND committed_token IS NOT NULL) OR (deleted=1 AND value IS NULL AND committed_token IS NULL))
        ) WITHOUT ROWID""",
    """CREATE INDEX fr_visible_keyset ON fr_entity(ns,birth) WHERE deleted=0""",
    # 准备数据不入可见索引；确认或重试只能针对同一票和修订。
    """CREATE TABLE fr_staging(
        ns INTEGER NOT NULL REFERENCES fr_namespace(id), canonical_key TEXT NOT NULL,
        expected_rev INTEGER NOT NULL CHECK(expected_rev>=0), token TEXT NOT NULL,
        value BLOB NOT NULL, source_signature BLOB NOT NULL,
        PRIMARY KEY(ns,canonical_key), UNIQUE(ns,token)) WITHOUT ROWID""",
    """CREATE TABLE fr_intent(
        ns INTEGER NOT NULL REFERENCES fr_namespace(id), canonical_key TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision>0), kind TEXT NOT NULL CHECK(kind IN ('transfer','reproject')),
        intent_key TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('prepared','applied','done')),
        source_signature BLOB NOT NULL, payload BLOB NOT NULL,
        PRIMARY KEY(ns,canonical_key,revision,kind,intent_key)) WITHOUT ROWID""",
    """CREATE INDEX fr_pending_intent ON fr_intent(ns,kind,phase,canonical_key,revision,intent_key)""",
    # 卷名标识物理户共享卷，不另造每域文件或帧格式。
    """CREATE TABLE fr_segment(
        ns INTEGER NOT NULL REFERENCES fr_namespace(id), canonical_key TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision>0), ordinal INTEGER NOT NULL CHECK(ordinal>=0),
        volume_key TEXT NOT NULL, byte_offset INTEGER NOT NULL CHECK(byte_offset>=0),
        byte_length INTEGER NOT NULL CHECK(byte_length>0), sha256 TEXT NOT NULL CHECK(length(sha256)=64),
        PRIMARY KEY(ns,canonical_key,revision,ordinal), UNIQUE(volume_key,byte_offset)) WITHOUT ROWID""",
    """CREATE TABLE fr_watermark(
        ns INTEGER NOT NULL REFERENCES fr_namespace(id), kind TEXT NOT NULL CHECK(kind IN ('export','reclaim')),
        canonical_key TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=0), witness BLOB NOT NULL,
        PRIMARY KEY(ns,kind)) WITHOUT ROWID""",
)

# Reserved canonical key outside the K0 business-key alphabet, shared only with offline export.
EXPORT_WATERMARK_KEY = '\0fr-export-all.v1'
