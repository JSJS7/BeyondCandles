"""The declarative base of every table, without any database connection.

Kept apart from app/database.py, which needs the connection settings: the models, and the
code that only builds queries with them, can then be imported without a .env file.
"""

from typing import ClassVar

from sqlalchemy import Table
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    __table__: ClassVar[Table]
