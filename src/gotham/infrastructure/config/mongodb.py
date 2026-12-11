#!/usr/bin/env python3
"""Database configuration and connection management"""

from pymongo import MongoClient
from pymongo.database import Database
import os
from typing import Optional


class DatabaseConfig:
    """Database configuration and connection management"""

    def __init__(
        self,
        connection_string: Optional[str] = None,
        database_name: Optional[str] = None,
    ):
        _uri = connection_string or os.getenv("MONGODB_URI")
        if not _uri:
            raise RuntimeError(
                "MONGODB_URI environment variable is required. Set it in your .env file."
            )
        self.connection_string = _uri
        _db = database_name or os.getenv("DATABASE_NAME")
        if not _db:
            raise RuntimeError(
                "DATABASE_NAME environment variable is required. Set it in your .env file."
            )
        self.database_name = _db
        self.client: Optional[MongoClient] = None
        self.db: Optional[Database] = None

    def connect(self) -> bool:
        """Establish database connection"""
        try:
            from gotham.infrastructure.storage.mongo.client import create_mongo_client

            self.client = create_mongo_client(self.connection_string)
            self.db = self.client[self.database_name]
            # Test connection
            self.client.admin.command("ping")
            return True
        except Exception as e:
            print(f"Database connection failed: {e}")
            return False

    def disconnect(self) -> None:
        """Close database connection"""
        if self.client:
            self.client.close()

    def get_database(self) -> Optional[Database]:
        """Get database instance"""
        if self.db is None:
            self.connect()
        return self.db
