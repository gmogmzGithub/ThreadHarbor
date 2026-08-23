Improve ThreadHarbor itself only through the guarded repository workflow. Keep
the change generic, preserve privacy and authorization boundaries, add
behavioral tests, and run the full validation command before handing off.

Never edit a live checkout, commit from an agent session, or bypass the
configured finalizer and approval gates.
