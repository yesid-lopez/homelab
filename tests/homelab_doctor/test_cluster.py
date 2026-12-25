import unittest

from helpers import FakeKube, ago, context, doctor


def meta(name, ns="demo", **kw):
    return {"metadata": {"name": name, "namespace": ns, **kw}}


def ready(status):
    return {"conditions": [{"type": "Ready", "status": status}]}


class Case(unittest.TestCase):
    def check(self, fn, items):
        try:
            got = fn(context(FakeKube(items)))
        except doctor.CheckError as error:  # what the runner turns into "unknown"
            return [doctor.Result("x", "x", "unknown", str(error))]
        self.assertTrue(got)
        return got

    def assertStatus(self, fn, items, *want):
        got = self.check(fn, items)
        self.assertEqual([r.status for r in got], list(want), got)
        return got


class Nodes(Case):
    def test_nodes(self):
        for status, want in [("True", "ok"), ("False", "fail"), ("Unknown", "fail")]:
            with self.subTest(status):
                node = meta("n1") | {"status": ready(status)}
                self.assertStatus(doctor.check_nodes, {"/nodes": [node]}, want)

    def test_no_nodes_is_unknown(self):
        self.assertStatus(doctor.check_nodes, {"/nodes": []}, "unknown")


class Workloads(Case):
    def items(self, deployments=(), daemonsets=(), jobs=(), cronjobs=()):
        return {"/deployments": list(deployments), "/statefulsets": [],
                "/daemonsets": list(daemonsets), "/cronjobs": list(cronjobs), "/jobs": list(jobs)}

    def job(self, name="j-1", owner=None, failed=True, **age):
        refs = [{"kind": "CronJob", "name": owner}] if owner else []
        kind = "Failed" if failed else "Complete"
        return meta(name, creationTimestamp=ago(**(age or {"hours": 1})), ownerReferences=refs) | {
            "status": {"conditions": [{"type": kind, "status": "True"}]}}

    def test_missing_replicas_is_failure_with_fix(self):
        d = meta("web") | {"spec": {"replicas": 2}, "status": {}}
        got = self.assertStatus(doctor.check_workloads, self.items([d]), "fail")
        self.assertIn("0/2", got[0].summary)
        self.assertEqual(got[0].fix, "kubectl -n demo describe deployment web")

    def test_replicas_default_to_one(self):
        d = meta("web") | {"spec": {}, "status": {}}
        self.assertStatus(doctor.check_workloads, self.items([d]), "fail")

    def test_scaled_to_zero_is_ok(self):
        d = meta("web") | {"spec": {"replicas": 0}, "status": {}}
        self.assertStatus(doctor.check_workloads, self.items([d]), "ok")

    def test_daemonset_missing_a_node(self):
        d = meta("agent") | {"status": {"desiredNumberScheduled": 2, "numberReady": 1}}
        self.assertStatus(doctor.check_workloads, self.items(daemonsets=[d]), "fail")

    def test_nothing_listed_is_unknown(self):
        self.assertStatus(doctor.check_workloads, self.items(), "unknown")

    def with_web(self, **kw):
        web = meta("web") | {"spec": {"replicas": 1}, "status": {"readyReplicas": 1}}
        return self.items([web], **kw)

    def test_failed_job_is_warning(self):
        self.assertStatus(doctor.check_workloads, self.with_web(jobs=[self.job()]), "warn")

    def test_completed_job_is_ok(self):
        self.assertStatus(doctor.check_workloads, self.with_web(jobs=[self.job(failed=False)]), "ok")

    def test_failed_job_is_forgiven_only_by_a_later_success(self):
        for success, want in [({"minutes": 5}, "ok"), ({"hours": 5}, "warn")]:
            with self.subTest(success):
                cron = meta("j") | {"status": {"lastSuccessfulTime": ago(**success)}}
                items = self.with_web(jobs=[self.job(owner="j", hours=1)], cronjobs=[cron])
                self.assertStatus(doctor.check_workloads, items, want)

    def test_many_failed_jobs_of_one_cronjob_are_one_warning(self):
        jobs = [self.job(f"j-{i}", owner="j") for i in range(3)]
        cron = meta("j") | {"status": {}}
        items = self.with_web(jobs=jobs, cronjobs=[cron])
        self.assertStatus(doctor.check_workloads, items, "warn")

    def test_failed_backup_job_is_left_to_the_backup_check(self):
        job = self.job(owner="minio-mirror-backup")
        job["metadata"]["namespace"] = "minio"
        self.assertStatus(doctor.check_workloads, self.with_web(jobs=[job]), "ok")


class Flux(Case):
    def test_flux(self):
        for status, spec, want in [
            ("True", {}, "ok"), ("False", {}, "fail"), ("Unknown", {}, "warn"),
            ("True", {"suspend": True}, "warn"), ("False", {"suspend": True}, "warn"),
        ]:
            with self.subTest(status=status, spec=spec):
                k = meta("apps") | {"spec": spec, "status": ready(status)}
                self.assertStatus(doctor.check_flux, {"/kustomizations": [k], "/helmreleases": []}, want)

    def test_nothing_listed_is_unknown(self):
        self.assertStatus(doctor.check_flux, {"/kustomizations": [], "/helmreleases": []}, "unknown")


class Longhorn(Case):
    def items(self, state="attached", robustness="healthy", available=True):
        return {
            "/volumes": [meta("v") | {"status": {"state": state, "robustness": robustness}}],
            "/backuptargets": [meta("default") | {"status": {"available": available}}],
        }

    def test_volumes(self):
        for state, robustness, want in [
            ("attached", "healthy", "ok"), ("attached", "degraded", "warn"),
            ("detached", "faulted", "fail"), ("detached", "unknown", "ok"),
            ("attached", "unknown", "warn"),
        ]:
            with self.subTest(state=state, robustness=robustness):
                self.assertStatus(doctor.check_longhorn, self.items(state, robustness), want)

    def test_backup_target_unavailable(self):
        self.assertStatus(doctor.check_longhorn, self.items(available=False), "fail")

    def test_empty_lists_are_unknown(self):
        self.assertStatus(doctor.check_longhorn, self.items() | {"/volumes": []}, "unknown")
        self.assertStatus(doctor.check_longhorn, self.items() | {"/backuptargets": []}, "unknown")


class Postgres(Case):
    def cluster(self, ready_instances=1, archiving="True"):
        return meta("db") | {
            "spec": {"instances": 1},
            "status": {"readyInstances": ready_instances,
                       "conditions": [{"type": "ContinuousArchiving", "status": archiving}]},
        }

    def test_postgres(self):
        for args, want in [((1, "True"), "ok"), ((0, "True"), "fail"), ((1, "False"), "warn"),
                           ((1, "Unknown"), "unknown"), ((1, None), "unknown")]:
            with self.subTest(args):
                self.assertStatus(doctor.check_postgres, {"/clusters": [self.cluster(*args)]}, want)

    def test_missing_ready_count_is_failure(self):
        c = self.cluster()
        del c["status"]["readyInstances"]
        self.assertStatus(doctor.check_postgres, {"/clusters": [c]}, "fail")

    def test_no_clusters_is_unknown(self):
        self.assertStatus(doctor.check_postgres, {"/clusters": []}, "unknown")


class Backups(Case):
    def items(self, minio=None, backups=None, drop=None, **daily):
        status = {"lastScheduleTime": ago(hours=9), "lastSuccessfulTime": ago(hours=9)}
        crons = []
        for ns, name in [("longhorn-system", "backup-daily"), ("longhorn-system", "snapshot-daily"),
                         ("minio", "minio-mirror-backup"), ("etcd-backup", "etcd-snapshot-offsite"),
                         ("etcd-backup", "sealed-secrets-keys-offsite")]:
            own = dict(status)
            if name == "minio-mirror-backup" and minio is not None:
                own = minio
            if name == "backup-daily":
                own |= daily
            if name != drop:
                crons.append(meta(name, ns) | {"status": own})
        good = [self.backup("completed", hours=9)]
        return {"/cronjobs": crons, "/clusters": [meta("db") | {"status": {}}],
                "/backups": good if backups is None else backups}

    def backup(self, phase, cluster="db", **age):
        status = {"phase": phase} | ({"stoppedAt": ago(**age)} if phase == "completed" else {})
        return meta(f"b-{phase}", creationTimestamp=ago(**age)) | {
            "spec": {"cluster": {"name": cluster}}, "status": status}

    def assertBackups(self, want, **kw):
        return self.assertStatus(doctor.check_backups, self.items(**kw), want)

    def test_all_recent(self):
        self.assertBackups("ok")

    def test_age_limits(self):
        def at(hours):
            return {"lastScheduleTime": ago(hours=hours), "lastSuccessfulTime": ago(hours=hours)}
        self.assertBackups("ok", **at(25))
        self.assertBackups("fail", **at(27))
        self.assertBackups("ok", minio=at(11))
        self.assertBackups("fail", minio=at(13))

    def test_last_run_failed_but_recent_good_one(self):
        missed = {"lastScheduleTime": ago(hours=1), "lastSuccessfulTime": ago(hours=7)}
        got = self.assertBackups("warn", minio=missed)
        self.assertEqual(
            got[0].fix,
            "kubectl -n minio create job --from=cronjob/minio-mirror-backup minio-mirror-backup-manual",
        )

    def test_run_in_progress_is_ok(self):
        running = {"lastScheduleTime": ago(minutes=1), "lastSuccessfulTime": ago(hours=6),
                   "active": [{"name": "x"}]}
        self.assertBackups("ok", minio=running)

    def test_never_succeeded_or_missing_is_failure(self):
        self.assertBackups("fail", minio={"lastScheduleTime": ago(hours=1)})
        self.assertBackups("fail", drop="etcd-snapshot-offsite")

    def test_suspended_backup_is_warning(self):
        items = self.items()
        items["/cronjobs"][0]["spec"] = {"suspend": True}
        self.assertStatus(doctor.check_backups, items, "warn")

    def test_no_postgres_clusters_is_unknown(self):
        self.assertStatus(doctor.check_backups, self.items() | {"/clusters": []}, "unknown")

    def test_postgres_ignores_misleading_cluster_field(self):
        items = self.items()
        items["/clusters"][0]["status"]["lastSuccessfulBackup"] = ago(days=200)
        self.assertStatus(doctor.check_backups, items, "ok")

    def test_postgres_latest_failed_but_recent_good_one(self):
        runs = [self.backup("completed", hours=20), self.backup("failed", hours=1)]
        self.assertBackups("warn", backups=runs)

    def test_postgres_old_or_no_good_backup(self):
        self.assertBackups("fail", backups=[self.backup("completed", hours=27)])
        self.assertBackups("fail", backups=[self.backup("failed", hours=1)])
        self.assertBackups("fail", backups=[])

    def test_postgres_backup_of_same_name_in_other_namespace_does_not_count(self):
        other = self.backup("completed", hours=1)
        other["metadata"]["namespace"] = "other"
        self.assertBackups("fail", backups=[other])


if __name__ == "__main__":
    unittest.main()
