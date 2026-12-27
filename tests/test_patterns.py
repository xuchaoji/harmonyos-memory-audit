import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import scan_patterns as scanner


class PatternTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = scanner.load_rules(ROOT / 'data/leak_patterns.json')

    def scan(self, code, ext='ets'):
        results = scanner.scan_file('sample.' + ext, code, self.rules)
        return {f['rule']: [h['line'] for h in f['hits']] for f in results}

    def test_skip_comments_and_strings_preserve_lines(self):
        code = '''// setTimeout(callback)
        /* emitter.on('event', cb)
           createImageSource() */
        const url = 'https://a/setInterval(a)'; const s = "new Worker()";
        const tpl = `first line
        globalThis.page = page;`;
        const timer = setInterval(cb, 100); // clearInterval(timer)
        const msg = 'clearInterval(timer)';'''
        self.assertEqual(self.scan(code), {'arkts-timer': [7]})

    def test_timer_type_handle_and_scope(self):
        code = '''struct A {
          start() { this.id = setInterval(cb, 1); this.y = setTimeout(cb, 1) }
          stop() { clearTimeout(this.id); clearTimeout(this.y) }
        }
        struct B { stop() { clearInterval(this.id) } }
        function f() { const id = setInterval(cb, 1) }
        function g() { clearInterval(id) }'''
        self.assertEqual(self.scan(code), {'arkts-timer': [2, 6]})

    def test_callbacks_and_event_names(self):
        code = '''this.target.addEventListener('click', this.cb)
        this.target.addEventListener('input', this.cb)
        this.target.removeEventListener("input", this.cb)
        this.target.removeEventListener('click', this.other)
        emitter.on(event, this.handle); emitter.off(event.eventId, this.handle)
        emitter.on(event, () => {}); emitter.off(event.eventId, this.handle)'''
        self.assertEqual(self.scan(code), {'arkts-event-listener': [1], 'arkts-emitter': [6]})

    def test_resource_identity(self):
        code = '''const src = image.createImageSource(bytes)
        const pm: image.PixelMap = await src.createPixelMap(opts)
        pm?.release()
        this.task = new worker.ThreadWorker('file.ets'); this.task.terminate()
        const player = await media.createAVPlayer(); other.release()'''
        self.assertEqual(self.scan(code), {'arkts-image-release': [1], 'arkts-media-release': [5]})

    def test_native_out_parameter(self):
        code = '''napi_create_reference(env, x, 1, &a);
        napi_create_reference(env, y, 1, &b); napi_delete_reference(env, b);
        napi_open_handle_scope(env, &scope); napi_close_handle_scope(env, other);
        napi_create_async_work(env, nullptr, name, run, done, data, &ctx->work);
        napi_delete_async_work(env, ctx->work);
        napi_create_threadsafe_function(env, fn, &tsfn);
        napi_release_threadsafe_function(tsfn, napi_tsfn_release);'''
        self.assertEqual(self.scan(code, 'cpp'), {'native-napi-reference': [1], 'native-napi-handle-scope': [3]})

    def test_window_and_observer(self):
        code = '''this.mainWindow.on('windowSizeChange', this.fn)
        this.mainWindow.off('keyboardHeightChange', this.fn)
        this.context.getUIObserver().on('routerPageUpdate', this.fn)
        this.context.getUIObserver().off('routerPageUpdate', this.fn)
        arbitrary.on('unrelated', cb)'''
        self.assertEqual(self.scan(code), {'arkts-window-listener': [1]})

    def test_occurrence_and_duplicate_handles(self):
        code = '''ForEach(a, fn); LazyForEach(b, fn);
        if (globalThis.page === this) {}
        this.job = setInterval(cb, 1);
        this.job = setInterval(cb, 1); clearInterval(this.job)'''
        self.assertEqual(self.scan(code), {'arkts-foreach': [1], 'arkts-timer': [4]})
