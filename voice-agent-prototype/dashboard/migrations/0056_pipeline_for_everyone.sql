-- The Pipeline for every workspace (27 Dec 2026, the owner's decision: whoever signs in sees it). New workspaces start
-- with it on, their calls sorted from the moment they are made; ./deploy.sh pipeline off still switches one off. The
-- workspaces there were already had it switched on by hand (./deploy.sh pipeline on), so none is changed here.
-- Nobody is called or messaged by it while a workspace's test numbers (pilot_numbers) are empty.

ALTER TABLE workspaces ALTER COLUMN pipeline SET DEFAULT true,
    ALTER COLUMN pipeline_since SET DEFAULT now();
