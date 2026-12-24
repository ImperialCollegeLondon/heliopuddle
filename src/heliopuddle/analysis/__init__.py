"""File analysis: what is inside a data file, and where it has gaps or bad data (ANA-02..ANA-06).

Pure functions on one local file, without a database or a store. The services
call :func:`~heliopuddle.analysis.readers.analyse_file` in a limited child
process (:mod:`heliopuddle.sandbox`). See docs/design/analysis.md.

* ``readers``: opens a CDF, CSV or Parquet file and puts the result together
* ``columns``: missing, bad and out-of-range values of one column
* ``timing``: gaps and the time between records
* ``result``: what comes back

This package imports pandas, so nothing the API process needs is here.
"""
