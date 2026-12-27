import os
import re
import unittest


STATIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "static"))
LOCAL_URL_PATTERN = re.compile(
    r"(?:https?|ws)://(?:localhost|127\.0\.0\.1|0\.0\.0\.0)(?::\d+)?",
    re.IGNORECASE,
)


class TestStaticApiUrls(unittest.TestCase):
    def test_static_scripts_do_not_use_local_urls(self):
        for root, _, files in os.walk(STATIC_DIR):
            for filename in files:
                if not filename.endswith(".js"):
                    continue
                path = os.path.join(root, filename)
                with self.subTest(path=os.path.relpath(path, STATIC_DIR)):
                    with open(path, encoding="utf-8") as script:
                        content = script.read()
                    self.assertIsNone(LOCAL_URL_PATTERN.search(content))

    def test_api_endpoints_are_relative(self):
        expected = {
            "m3c-chatbot.js": (
                "const API_URL_RAG = '/api/query/rag';",
                "const API_URL_SIMPLE = '/api/query/simple';",
                "const API_URL_COMPARE = '/api/query/compare';",
                "const API_URL_RAG_HISTORY = '/api/query/single-doc-rag';",
            ),
            "chatFunctions.js": (
                "const API_URL_OBSERVATION_OPEN = '/api/observations/document-open';",
                "const API_URL_OBSERVATION_CLOSE = '/api/observations/document-close';",
                "let pdfUrl = `/get_pdf/by_id?resource_id=${resource_id}`;",
            ),
            "feedback.js": (
                "const API_URL_FEEDBACK = '/api/feedback';",
            ),
            "test-mediation.js": (
                "const API_URL_RAG = '/api/query/rag';",
                "const API_URL_DOCUMENTS = '/api/documents';",
                "const API_URL_MESSAGE = '/api/sessions/questions/message/'",
                "const API_URL_SESSION_INIT = '/api/sessions/questions/init';",
                "const pdfUrl = `/get_pdf/by_id?resource_id=${resId}`;",
            ),
            "rag_tutorial.js": (
                'fetch("/api/query/rag/tutorial"',
            ),
        }
        for filename, snippets in expected.items():
            with self.subTest(filename=filename):
                with open(os.path.join(STATIC_DIR, filename), encoding="utf-8") as script:
                    content = script.read()
                for snippet in snippets:
                    self.assertIn(snippet, content)

    def test_prior_read_widget_is_loaded_before_consumers(self):
        template_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "templates", "pages")
        )
        pages = {
            "question_session": (
                "question_session.html",
                "question_session.j2",
                ("chatFunctions.js", "test-mediation.js"),
            ),
            "m3c-chatbot": (
                "m3c-chatbot.html",
                "m3c-chatbot.j2",
                ("chatFunctions.js", "m3c-chatbot.js"),
            ),
        }
        for static_name, template_name, consumers in pages.values():
            paths = (
                os.path.join(STATIC_DIR, static_name),
                os.path.join(template_dir, template_name),
            )
            for path in paths:
                with self.subTest(path=os.path.relpath(path, STATIC_DIR)):
                    with open(path, encoding="utf-8") as page:
                        content = page.read()
                    self.assertIn("prior_read_widget.js", content)
                    widget_position = content.index("prior_read_widget.js")
                    for consumer in consumers:
                        self.assertLess(widget_position, content.index(consumer))


if __name__ == "__main__":
    unittest.main()
