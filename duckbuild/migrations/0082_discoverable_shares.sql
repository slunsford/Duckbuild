-- The shares Duckbuild keeps for developers and other accounts to attach, a flights environment's and run
-- history's, are discoverable, so they're listed where people attach shares. The semantic layer's stays hidden: only
-- the semantic service attaches it. The reconcile plan replaces each in MotherDuck, which a person confirms.
update environment_shares set visibility = 'discoverable'
where managed and not for_semantic and access = 'restricted' and visibility = 'hidden';
