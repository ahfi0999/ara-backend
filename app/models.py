"""ORM mappings to existing LMS tables, without schema creation or backfills."""
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import Boolean, DateTime, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, ENUM, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TrainingProgram(Base):
    __tablename__ = 'TrainingProgram'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    picture: Mapped[str] = mapped_column(Text)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    liveLink: Mapped[str | None] = mapped_column(Text)
    contentLink: Mapped[str | None] = mapped_column(Text)
    modulesOrder: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list)
    resumeFiles: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    users: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    createdAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updatedAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class AppSettings(Base):
    __tablename__ = 'AppSettings'
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    platformName: Mapped[str] = mapped_column(Text, default='LMS Platform')
    supportEmail: Mapped[str] = mapped_column(Text, default='')
    timezone: Mapped[str] = mapped_column(Text, default='UTC')
    maintenanceMode: Mapped[bool] = mapped_column(Boolean, default=False)
    maintenanceMessage: Mapped[str] = mapped_column(Text, default='We are currently undergoing scheduled maintenance. Please check back soon.')
    selfEnrollment: Mapped[bool] = mapped_column(Boolean, default=True)
    defaultTrainingBatchCapacity: Mapped[int] = mapped_column(Integer, default=30)
    waitlistEnabled: Mapped[bool] = mapped_column(Boolean, default=False)
    notifyOnEnrollment: Mapped[bool] = mapped_column(Boolean, default=True)
    notifyOnCompletion: Mapped[bool] = mapped_column(Boolean, default=True)
    notifyOnTrainingCertificate: Mapped[bool] = mapped_column(Boolean, default=True)
    adminAlertEmail: Mapped[str] = mapped_column(Text, default='')
    trainingCertificateIssuer: Mapped[str] = mapped_column(Text, default='')
    autoIssueTrainingCertificate: Mapped[bool] = mapped_column(Boolean, default=False)
    allowedDomains: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    sessionTimeoutMinutes: Mapped[int] = mapped_column(Integer, default=1440)
    updatedAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class User(Base):
    __tablename__ = 'User'
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    traineeId: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text)


class Enrollment(Base):
    __tablename__ = 'Enrollment'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    userId: Mapped[str] = mapped_column(Text)
    trainingProgramId: Mapped[int] = mapped_column(Integer)
    trainingBatchId: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(ENUM('ACTIVE', 'COMPLETED', 'EXPIRED', 'CANCELLED', name='EnrollmentStatus', create_type=False), default='ACTIVE')
    enrolledAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    enrolledBy: Mapped[str | None] = mapped_column(Text)
    expiresAt: Mapped[datetime | None] = mapped_column(DateTime)
    startedAt: Mapped[datetime | None] = mapped_column(DateTime)
    completedAt: Mapped[datetime | None] = mapped_column(DateTime)
    progressPct: Mapped[int] = mapped_column(Integer, default=0)
    updatedAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class AppEvent(Base):
    __tablename__ = 'AppEvent'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(ENUM('TRAINING_PROGRAM_ACCESS', name='AppEventType', create_type=False), default='TRAINING_PROGRAM_ACCESS')
    userId: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSONB)
    createdAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Attachment(Base):
    __tablename__ = 'Attachment'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    file: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    createdAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    projectFilesTrainingProgramId: Mapped[int | None] = mapped_column(Integer)
    resourceFilesTrainingProgramId: Mapped[int | None] = mapped_column(Integer)
    topicId: Mapped[int | None] = mapped_column(Integer)


class EmailAccount(Base):
    __tablename__ = 'EmailAccount'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text)
    imapHost: Mapped[str] = mapped_column(Text, default='imap.gmail.com')
    imapPort: Mapped[int] = mapped_column(Integer, default=993)
    smtpHost: Mapped[str] = mapped_column(Text, default='smtp.gmail.com')
    smtpPort: Mapped[int] = mapped_column(Integer, default=587)
    appPassword: Mapped[str] = mapped_column(Text)
    isDefault: Mapped[bool] = mapped_column(Boolean, default=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class EmailLog(Base):
    __tablename__ = 'EmailLog'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    to: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    template: Mapped[str | None] = mapped_column(Text)
    sentBy: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(ENUM('SENT', 'FAILED', name='EmailLogStatus', create_type=False), default='SENT')
    error: Mapped[str | None] = mapped_column(Text)
    createdAt: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CRM(Base):
    __tablename__ = 'CRM'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    userId: Mapped[str | None] = mapped_column(Text)
    enrollmentId: Mapped[int | None] = mapped_column(Integer)
    firstName: Mapped[str] = mapped_column(Text)
    lastName: Mapped[str] = mapped_column(Text)
    phoneNumber: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text)
    totalFee: Mapped[Decimal] = mapped_column(Numeric(12,2))
    paid: Mapped[Decimal] = mapped_column(Numeric(12,2), default=0)
    due: Mapped[Decimal] = mapped_column(Numeric(12,2))
    dueDate: Mapped[datetime | None] = mapped_column(DateTime)
    proofOfPayment: Mapped[str | None] = mapped_column(Text)
    trainingProgramId: Mapped[int] = mapped_column(Integer)
    assignedTrainer: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(ENUM('LEAD','ENROLLED','ACTIVE','COMPLETED','DROPPED', name='CRMStatus',create_type=False),default='ENROLLED')
    followUpDate: Mapped[datetime | None] = mapped_column(DateTime)
    followUpCompletedAt: Mapped[datetime | None] = mapped_column(DateTime)
    followUpCompletedBy: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    createdAt: Mapped[datetime] = mapped_column(DateTime,server_default=func.now())
    updatedAt: Mapped[datetime] = mapped_column(DateTime,server_default=func.now(),onupdate=func.now())


class CRMActivity(Base):
    __tablename__ = 'CRMActivity'
    id: Mapped[int] = mapped_column(Integer,primary_key=True)
    crmId: Mapped[int | None] = mapped_column(Integer)
    subjectName: Mapped[str] = mapped_column(Text)
    type: Mapped[str] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text)
    actorId: Mapped[str | None] = mapped_column(Text)
    actorEmail: Mapped[str | None] = mapped_column(Text)
    createdAt: Mapped[datetime] = mapped_column(DateTime,server_default=func.now())


def record(value: Base):
    result = {}
    for column in value.__table__.columns:
        item = getattr(value, column.key)
        if isinstance(item, datetime) and item.tzinfo is None:
            item = item.replace(tzinfo=timezone.utc)
        result[column.key] = item
    return result
