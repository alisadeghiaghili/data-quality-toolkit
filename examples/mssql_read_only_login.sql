-- examples/mssql_read_only_login.sql
--
-- A dedicated read-only login for DQT on SQL Server.
--
-- Why this exists: the "sqlserver" dialect is ReadOnlyEnforcement.ADVISORY.
-- SQL Server has no driver-level read-only mode -- the ODBC access-mode hint
-- DQT sets is a request the driver may ignore -- so on that database DQT's
-- guarantee rests on two layers:
--
--   1. DQT's own refusal to build mutating SQL (the application layer), and
--   2. the privileges of the login you connect with (the server layer).
--
-- A login created as below holds no write permission anywhere, so layer 2 is
-- real: a write that reaches the server fails with error 229 (permission
-- denied), and DQT's read-only probe (SqlServerDialect.probe_read_only)
-- verifies exactly that -- a connection made with this login and
-- read_only=True opens without a warning. Silence means verified.
--
-- Usage: run this as an admin (sysadmin or securityadmin) while connected to
-- the target database, choose a strong password, then point DQT at the new
-- login:
--
--     mssql://dqt_reader:<password>@host:1433/database
--
-- Verification (optional): discovery must still find tables -- VIEW
-- DEFINITION is what makes it work; without it DQT reports an empty database
-- rather than an error.

CREATE LOGIN [dqt_reader] WITH PASSWORD = '<choose-a-strong-one>';
CREATE USER [dqt_reader] FOR LOGIN [dqt_reader];

-- Read access to every table's data. db_datareader grants SELECT and nothing
-- else: the login holds no INSERT/UPDATE/DELETE/ALTER/CONTROL anywhere.
ALTER ROLE [db_datareader] ADD MEMBER [dqt_reader];

-- Metadata visibility: without this, discovery finds no tables and DQT
-- reports an empty database rather than an error.
GRANT VIEW DEFINITION TO [dqt_reader];

-- Optional, per-table defence in depth: an explicit DENY beats any later
-- GRANT, so a future role change cannot silently hand this login write rights
-- on a table you care about. INSERT/UPDATE/DELETE are object-level
-- permissions -- there is no database-scope DENY for them -- so this is
-- repeated per table:
--
-- DENY INSERT, UPDATE, DELETE ON [dbo].[orders] TO [dqt_reader];

-- Cleanup, if ever needed:
-- DROP USER [dqt_reader];
-- DROP LOGIN [dqt_reader];