"""Configuration management from environment variables."""

import os
from dataclasses import dataclass


@dataclass
class MongoDBConfig:
    """MongoDB connection configuration."""

    host: str
    port: int
    user: str
    password: str
    database: str
    auth_database: str
    tls: bool
    readonly: bool
    uri: str

    @property
    def connection_string(self) -> str:
        """Build MongoDB connection string.

        If uri is provided, use it directly. Otherwise build from individual params.
        """
        if self.uri:
            return self.uri

        if self.user and self.password:
            return (
                f"mongodb://{self.user}:{self.password}@{self.host}:{self.port}"
                f"/{self.database}?authSource={self.auth_database}"
            )
        return f"mongodb://{self.host}:{self.port}/{self.database}"


def get_mongodb_config() -> MongoDBConfig:
    """Load MongoDB configuration from environment variables."""
    return MongoDBConfig(
        host=os.environ.get("MONGODB_HOST", "localhost"),
        port=int(os.environ.get("MONGODB_PORT", "27017")),
        user=os.environ.get("MONGODB_USER", ""),
        password=os.environ.get("MONGODB_PASSWORD", ""),
        database=os.environ.get("MONGODB_DB", "admin"),
        auth_database=os.environ.get("MONGODB_AUTH_DB", "admin"),
        tls=os.environ.get("MONGODB_TLS", "false").lower() in ("true", "1", "yes"),
        readonly=os.environ.get("MONGODB_READONLY", "true").lower() in ("true", "1", "yes"),
        uri=os.environ.get("MONGODB_URI", ""),
    )
