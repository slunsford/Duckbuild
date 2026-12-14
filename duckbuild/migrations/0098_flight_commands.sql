-- A custom run of flights, as it was typed: `flight orders+ customers` runs both, then builds what's downstream of what
-- orders loaded. Its steps say the first part; which flights to build from is only here.
alter table runs add column flight_command text;
