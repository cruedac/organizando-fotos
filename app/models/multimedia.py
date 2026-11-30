from datetime import datetime

from sqlalchemy import Index

from app import db


class MultimediaFile(db.Model):
    """Persistent inventory record for one multimedia file path."""

    __tablename__ = 'multimedia_file'

    id = db.Column(db.Integer, primary_key=True)
    path = db.Column(db.String(1024), nullable=False, unique=True)
    folder_path = db.Column(db.String(1024), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    extension = db.Column(db.String(20), nullable=False, index=True)
    media_type = db.Column(db.String(20), nullable=False, index=True)
    size_bytes = db.Column(db.BigInteger)
    mtime_ns = db.Column(db.BigInteger)
    sha256 = db.Column(db.String(64), index=True)
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    format = db.Column(db.String(30))
    captured_at = db.Column(db.DateTime)
    camera_make = db.Column(db.String(100))
    camera_model = db.Column(db.String(150))
    indexed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_seen_token = db.Column(db.String(36), index=True)
    status = db.Column(db.String(20), nullable=False, default='indexed', index=True)
    error_message = db.Column(db.Text)

    __table_args__ = (
        Index('ix_multimedia_file_size_bytes', 'size_bytes'),
    )


class MultimediaIndexJob(db.Model):
    """Durable progress and resumable state for an inventory indexing job."""

    __tablename__ = 'multimedia_index_job'

    id = db.Column(db.Integer, primary_key=True)
    root_path = db.Column(db.String(1024), nullable=False, index=True)
    active_lock = db.Column(db.String(30), unique=True)
    status = db.Column(db.String(24), nullable=False, default='pending', index=True)
    scan_token = db.Column(db.String(36), nullable=False)
    force_rehash = db.Column(db.Boolean, nullable=False, default=False)
    files_found = db.Column(db.Integer, nullable=False, default=0)
    files_processed = db.Column(db.Integer, nullable=False, default=0)
    files_skipped = db.Column(db.Integer, nullable=False, default=0)
    files_with_errors = db.Column(db.Integer, nullable=False, default=0)
    directories_scanned = db.Column(db.Integer, nullable=False, default=0)
    directories_with_errors = db.Column(db.Integer, nullable=False, default=0)
    last_path = db.Column(db.String(1024))
    error_message = db.Column(db.Text)
    lease_expires_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
