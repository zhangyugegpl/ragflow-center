"""Separate, bounded pools for run coordinators and their independent file jobs."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait


class ExecutionPool:
    def __init__(self, settings):
        self.file_concurrency = settings.file_concurrency
        self._runs = ThreadPoolExecutor(max_workers=settings.worker_concurrency, thread_name_prefix='workflow')
        self._files = ThreadPoolExecutor(max_workers=self.file_concurrency, thread_name_prefix='file')

    def submit_run(self, function, *args, **kwargs):
        return self._runs.submit(function, *args, **kwargs)

    def map_files(self, function, identifiers):
        identifiers = iter(identifiers)
        results, pending = [], {}
        def submit_next():
            try:
                identifier = next(identifiers)
            except StopIteration:
                return
            index = len(results)
            results.append(None)
            pending[self._files.submit(function, identifier)] = index
        try:
            for _ in range(self.file_concurrency):
                submit_next()
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    results[pending.pop(future)] = future.result()
                    submit_next()
            return results
        except BaseException:
            for future in pending:
                future.cancel()
            wait(pending)
            raise

    def shutdown(self):
        # Coordinators must join their file jobs before the shared file pool closes.
        self._runs.shutdown(wait=True, cancel_futures=True)
        self._files.shutdown(wait=True, cancel_futures=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.shutdown()
