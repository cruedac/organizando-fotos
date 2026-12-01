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
    visual_phash = db.Column(db.String(16), index=True)
    visual_dhash = db.Column(db.String(16))
    visual_algorithm_version = db.Column(db.Integer)
    visual_status = db.Column(db.String(16), index=True)
    visual_analyzed_at = db.Column(db.DateTime)
    visual_error = db.Column(db.Text)
    visual_signature = db.Column(db.String(255))

    __table_args__ = (
        Index('ix_multimedia_file_size_bytes', 'size_bytes'),
    )


class MultimediaDuplicateReview(db.Model):
    """A user's review decision tied to the exact digest of an inventory row."""

    __tablename__ = 'multimedia_duplicate_review'

    file_id = db.Column(
        db.Integer,
        db.ForeignKey('multimedia_file.id', ondelete='CASCADE'),
        primary_key=True,
    )
    sha256 = db.Column(db.String(64), nullable=False, index=True)
    decision = db.Column(db.String(16), nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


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


class MultimediaVisualJob(db.Model):
    """Durable progress for an independent perceptual-image analysis job."""

    __tablename__ = 'multimedia_visual_job'

    id = db.Column(db.Integer, primary_key=True)
    root_path = db.Column(db.String(1024), nullable=False, index=True)
    selection_json = db.Column(db.Text)
    force_reanalysis = db.Column(db.Boolean, nullable=False, default=False)
    algorithm_version = db.Column(db.Integer, nullable=False)
    active_lock = db.Column(db.String(30), unique=True)
    scan_token = db.Column(db.String(36), nullable=False)
    status = db.Column(db.String(24), nullable=False, default='pending', index=True)
    files_total = db.Column(db.Integer, nullable=False, default=0)
    files_processed = db.Column(db.Integer, nullable=False, default=0)
    files_skipped = db.Column(db.Integer, nullable=False, default=0)
    files_with_errors = db.Column(db.Integer, nullable=False, default=0)
    last_file_id = db.Column(db.Integer, nullable=False, default=0)
    last_filename = db.Column(db.String(255))
    error_message = db.Column(db.Text)
    lease_expires_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)


class MultimediaOperationLock(db.Model):
    """Cross-type, database-backed exclusion lock for one inventory root."""

    __tablename__ = 'multimedia_operation_lock'

    root_path = db.Column(db.String(1024), primary_key=True)
    job_type = db.Column(db.String(16), nullable=False)
    job_id = db.Column(db.Integer, nullable=False)
    scan_token = db.Column(db.String(36), nullable=False, unique=True)
