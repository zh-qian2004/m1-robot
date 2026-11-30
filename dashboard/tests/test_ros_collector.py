import sys
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ros_collector import ROSCollector  # noqa: E402


class _Store:
    config = {
        "sensors": {"lidar": {"presence_topic": "/lidar"}},
        "topics": {"head": {"name": "/head"}},
    }

    def __init__(self):
        self.graph = None

    def update_graph(self, nodes, topics, publisher_counts):
        self.graph = (nodes, topics, publisher_counts)


class _GraphNode:
    def get_node_names_and_namespaces(self):
        return [("zeta", "/"), ("alpha", "/robot")]

    def get_topic_names_and_types(self):
        return [("/head", ["std_msgs/msg/Int16MultiArray"])]

    def count_publishers(self, topic):
        return {"/head": 1, "/lidar": 2}[topic]


class _Message:
    data = None


class _Publisher:
    def __init__(self, subscriptions=1):
        self.subscriptions = subscriptions
        self.messages = []

    def get_subscription_count(self):
        return self.subscriptions

    def publish(self, message):
        self.messages.append(message)


class ROSCollectorTest(unittest.TestCase):
    def test_collect_graph_only_when_called(self):
        store = _Store()
        collector = ROSCollector(store)
        self.assertIsNone(store.graph)
        collector._collect_graph(_GraphNode())
        self.assertEqual(store.graph, (
            ["/robot/alpha", "/zeta"],
            {"/head": ["std_msgs/msg/Int16MultiArray"]},
            {"/lidar": 2, "/head": 1},
        ))

    def test_head_command_uses_collector_publisher(self):
        collector = ROSCollector(_Store())
        publisher = _Publisher()
        collector.head_publisher = publisher
        collector.head_message_type = _Message
        self.assertTrue(collector.head_command_ready())
        collector.publish_head_command([120, 250, 100, 100])
        self.assertEqual(publisher.messages[0].data, [120, 250, 100, 100])

    def test_head_command_rejects_missing_subscriber(self):
        collector = ROSCollector(_Store())
        collector.head_publisher = _Publisher(subscriptions=0)
        collector.head_message_type = _Message
        self.assertFalse(collector.head_command_ready())
        with self.assertRaisesRegex(RuntimeError, "no subscriber"):
            collector.publish_head_command([0, 250, 100, 100])


if __name__ == "__main__":
    unittest.main()
