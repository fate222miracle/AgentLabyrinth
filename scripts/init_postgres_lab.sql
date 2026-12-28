\set writer_password `cat /run/lab-db/password`
CREATE ROLE lab_writer LOGIN PASSWORD :'writer_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE episodes TO lab_writer;
GRANT USAGE, CREATE ON SCHEMA public TO lab_writer;
