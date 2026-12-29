from datetime import datetime

from sqlalchemy import Index, UniqueConstraint

from app import db

METADATA_TABLES = frozenset({
    'multimedia_metadata', 'multimedia_metadata_job', 'multimedia_metadata_checkpoint',
})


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
    indexed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_seen_token = db.Column(db.String(36), index=True)
    last_verified_job_id = db.Column(db.Integer)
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


class MultimediaMetadata(db.Model):
    """Metadata for a manifested path, including paths not hashed yet."""

    __tablename__ = 'multimedia_metadata'
    __table_args__ = (
        UniqueConstraint('path', 'origin', name='uq_multimedia_metadata_path_origin'),
        Index('ix_multimedia_metadata_content', 'sha256', 'profile_version', 'origin'),
    )

    id = db.Column(db.Integer, primary_key=True)
    path = db.Column(db.String(1024), nullable=False)
    origin = db.Column(db.String(16), nullable=False, default='embedded')
    sidecar_path = db.Column(db.String(1024))
    status = db.Column(db.String(20), nullable=False, default='pending')
    error_code = db.Column(db.String(48))
    size_bytes = db.Column(db.BigInteger, nullable=False)
    mtime_ns = db.Column(db.BigInteger, nullable=False)
    sha256 = db.Column(db.String(64))
    exiftool_version = db.Column(db.String(32))
    profile_version = db.Column(db.Integer, nullable=False)
    processed_at = db.Column(db.DateTime)
    file_type = db.Column(db.String(32))
    camera_make = db.Column(db.String(128))
    camera_model = db.Column(db.String(128))
    lens_model = db.Column(db.String(256))
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    orientation = db.Column(db.Integer)
    iso = db.Column(db.Integer)
    aperture = db.Column(db.Float)
    exposure_seconds = db.Column(db.Float)
    focal_length_mm = db.Column(db.Float)
    captured_at = db.Column(db.DateTime)
    captured_at_utc = db.Column(db.DateTime)
    capture_source = db.Column(db.String(128))
    capture_timezone = db.Column(db.String(16))
    capture_offset = db.Column(db.String(8))
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)
    altitude_m = db.Column(db.Float)
    duration_seconds = db.Column(db.Float)
    frame_rate = db.Column(db.Float)
    rotation = db.Column(db.Float)
    video_codec = db.Column(db.String(64))
    audio_codec = db.Column(db.String(64))
    audio_channels = db.Column(db.Integer)
    payload = db.Column(db.JSON)


class MultimediaMetadataJob(db.Model):
    """Durable metadata extraction job pinned to a discovery generation."""

    __tablename__ = 'multimedia_metadata_job'

    id = db.Column(db.Integer, primary_key=True)
    root_path = db.Column(db.String(1024), nullable=False)
    discovery_root_id = db.Column(db.Integer, nullable=False)
    discovery_generation = db.Column(db.Integer, nullable=False)
    discovery_folder_id = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(24), nullable=False, default='pending', index=True)
    force_extraction = db.Column(db.Boolean, nullable=False, default=False)
    scan_token = db.Column(db.String(36))
    lease_expires_at = db.Column(db.DateTime)
    worker_pid = db.Column(db.Integer)
    worker_process_started_at = db.Column(db.BigInteger)
    diagnostic = db.Column(db.JSON)
    last_confirmed_batch = db.Column(db.Integer)
    heartbeat_at = db.Column(db.DateTime)
    cancel_requested_at = db.Column(db.DateTime)
    current_folder = db.Column(db.String(1024))
    current_batch = db.Column(db.Integer, nullable=False, default=0)
    files_extracted = db.Column(db.Integer, nullable=False, default=0)
    files_without_metadata = db.Column(db.Integer, nullable=False, default=0)
    warnings_count = db.Column(db.Integer, nullable=False, default=0)
    elapsed_seconds = db.Column(db.Float, nullable=False, default=0)
    attempt_started_at = db.Column(db.DateTime)
    files_found = db.Column(db.Integer, nullable=False, default=0)
    files_processed = db.Column(db.Integer, nullable=False, default=0)
    files_skipped = db.Column(db.Integer, nullable=False, default=0)
    files_with_errors = db.Column(db.Integer, nullable=False, default=0)
    last_path = db.Column(db.String(1024))
    error_code = db.Column(db.String(48))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)


class MultimediaMetadataCheckpoint(db.Model):
    """Result committed in the same transaction as the file metadata."""

    __tablename__ = 'multimedia_metadata_checkpoint'

    job_id = db.Column(db.Integer, db.ForeignKey('multimedia_metadata_job.id', ondelete='CASCADE'),
                       primary_key=True)
    file_id = db.Column(db.Integer, primary_key=True)
    outcome = db.Column(db.String(24), nullable=False)
    warning_count = db.Column(db.Integer, nullable=False, default=0)
    error_code = db.Column(db.String(48))


class MultimediaIndexJob(db.Model):
    """Durable progress and resumable state for an inventory indexing job."""

    __tablename__ = 'multimedia_index_job'

    id = db.Column(db.Integer, primary_key=True)
    root_path = db.Column(db.String(1024), nullable=False, index=True)
    active_lock = db.Column(db.String(30), unique=True)
    status = db.Column(db.String(24), nullable=False, default='pending', index=True)
    scan_token = db.Column(db.String(36), nullable=False)
    force_rehash = db.Column(db.Boolean, nullable=False, default=False)
    automatic_discovery_job_id = db.Column(db.Integer)
    request_key = db.Column(db.String(64))
    discovery_root_id = db.Column(db.Integer)
    discovery_generation = db.Column(db.Integer)
    discovery_folder_id = db.Column(db.Integer)
    worker_pid = db.Column(db.Integer)
    worker_process_started_at = db.Column(db.BigInteger)
    cancel_requested_at = db.Column(db.DateTime)
    checkpoint_folder_id = db.Column(db.Integer)
    checkpoint_file_id = db.Column(db.Integer)
    pass_token = db.Column(db.String(36))
    phase = db.Column(db.String(40))
    current_item = db.Column(db.String(1024))
    heartbeat_at = db.Column(db.DateTime)
    checkpoint_at = db.Column(db.DateTime)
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


    __table_args__ = (
        Index('uq_multimedia_index_job_request', 'request_key', unique=True,
              sqlite_where=request_key.is_not(None)),
    )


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
    discovery_root_id = db.Column(db.Integer)
    discovery_generation = db.Column(db.Integer)
    discovery_folder_id = db.Column(db.Integer)
    worker_pid = db.Column(db.Integer)
    worker_process_started_at = db.Column(db.BigInteger)
    cancel_requested_at = db.Column(db.DateTime)
    phase = db.Column(db.String(40))
    current_item = db.Column(db.String(1024))
    heartbeat_at = db.Column(db.DateTime)
    checkpoint_at = db.Column(db.DateTime)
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


class MultimediaRoot(db.Model):
    """A configured multimedia location registered for folder discovery."""

    __tablename__ = 'multimedia_root'

    id = db.Column(db.Integer, primary_key=True)
    root_path = db.Column(db.String(1024), nullable=False, unique=True)
    label = db.Column(db.String(150), nullable=False)
    location_type = db.Column(db.String(20), nullable=False, default='local')
    availability_status = db.Column(
        db.String(24), nullable=False, default='unknown', index=True
    )
    discovery_generation = db.Column(db.Integer, nullable=False, default=0)
    active_generation = db.Column(db.Integer)
    candidate_generation = db.Column(db.Integer)
    include_subfolders = db.Column(db.Boolean, nullable=False, default=True)
    last_checked_at = db.Column(db.DateTime)
    last_error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class MultimediaFolder(db.Model):
    """One discovered folder and its direct-entry counts."""

    __tablename__ = 'multimedia_folder'

    id = db.Column(db.Integer, primary_key=True)
    root_id = db.Column(
        db.Integer,
        db.ForeignKey('multimedia_root.id', ondelete='CASCADE'),
        nullable=False,
    )
    parent_id = db.Column(
        db.Integer,
        db.ForeignKey('multimedia_folder.id', ondelete='CASCADE'),
    )
    path = db.Column(db.String(1024), nullable=False)
    relative_path = db.Column(db.String(1024), nullable=False, default='')
    name = db.Column(db.String(255), nullable=False)
    direct_file_count = db.Column(db.Integer, nullable=False, default=0)
    direct_media_file_count = db.Column(db.Integer, nullable=False, default=0)
    direct_subfolder_count = db.Column(db.Integer, nullable=False, default=0)
    discovery_status = db.Column(
        db.String(24), nullable=False, default='pending', index=True
    )
    discovery_generation = db.Column(db.Integer, nullable=False, default=0)
    last_discovered_at = db.Column(db.DateTime)
    error_count = db.Column(db.Integer, nullable=False, default=0)
    last_error = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            'root_id',
            'discovery_generation',
            'path',
            name='uq_multimedia_folder_generation_path',
        ),
        Index(
            'ix_multimedia_folder_parent',
            'root_id',
            'discovery_generation',
            'parent_id',
        ),
        Index(
            'ix_multimedia_folder_generation_status',
            'root_id',
            'discovery_generation',
            'discovery_status',
        ),
    )


class MultimediaDiscoveredFile(db.Model):
    """One file entry recorded for a specific root discovery generation."""

    __tablename__ = 'multimedia_discovered_file'

    id = db.Column(db.Integer, primary_key=True)
    root_id = db.Column(
        db.Integer,
        db.ForeignKey('multimedia_root.id', ondelete='CASCADE'),
        nullable=False,
    )
    discovery_generation = db.Column(db.Integer, nullable=False)
    folder_id = db.Column(
        db.Integer,
        db.ForeignKey('multimedia_folder.id', ondelete='CASCADE'),
        nullable=False,
    )
    path = db.Column(db.String(1024), nullable=False)
    relative_path = db.Column(db.String(1024), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    extension = db.Column(db.String(20), nullable=False, default='')
    size_bytes = db.Column(db.BigInteger)
    mtime_ns = db.Column(db.BigInteger)
    media_type = db.Column(db.String(20))
    attempt_token = db.Column(db.String(36), nullable=False)
    stat_error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )

    __table_args__ = (
        UniqueConstraint(
            'root_id',
            'discovery_generation',
            'path',
            name='uq_multimedia_discovered_file_generation_path',
        ),
        Index(
            'ix_multimedia_discovered_file_generation_folder',
            'root_id',
            'discovery_generation',
            'folder_id',
            'id',
        ),
    )


class MultimediaDiscoveryJob(db.Model):
    """Durable, resumable progress for discovering one configured root."""

    __tablename__ = 'multimedia_discovery_job'

    id = db.Column(db.Integer, primary_key=True)
    root_id = db.Column(
        db.Integer,
        db.ForeignKey('multimedia_root.id', ondelete='CASCADE'),
        nullable=False,
        index=True,
    )
    generation = db.Column(db.Integer, nullable=False)
    active_lock = db.Column(db.String(1024), unique=True)
    scan_token = db.Column(db.String(36), nullable=False, unique=True)
    status = db.Column(db.String(24), nullable=False, default='pending', index=True)
    include_subfolders = db.Column(db.Boolean, nullable=False, default=True)
    verification_path = db.Column(db.String(1024))
    automatic_sha_path = db.Column(db.String(1024))
    automatic_sha_error = db.Column(db.Text)
    folders_total = db.Column(db.Integer, nullable=False, default=0)
    folders_processed = db.Column(db.Integer, nullable=False, default=0)
    folders_with_errors = db.Column(db.Integer, nullable=False, default=0)
    files_found = db.Column(db.Integer, nullable=False, default=0)
    file_manifest_version = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default='0',
    )
    last_folder_path = db.Column(db.String(1024))
    last_completed_folder_path = db.Column(db.String(1024))
    error_message = db.Column(db.Text)
    cancel_requested_at = db.Column(db.DateTime)
    worker_pid = db.Column(db.Integer)
    worker_process_started_at = db.Column(db.BigInteger)
    worker_parent_pid = db.Column(db.Integer)
    worker_parent_started_at = db.Column(db.BigInteger)
    worker_owner_token = db.Column(db.String(36))
    lease_expires_at = db.Column(db.DateTime)
    phase = db.Column(db.String(40))
    current_item = db.Column(db.String(1024))
    heartbeat_at = db.Column(db.DateTime)
    checkpoint_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
