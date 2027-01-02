# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Label lookup should reuse graph edges' first-occurrence positions."""

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("directed", [False, True])
@pytest.mark.parametrize("repetitions", [1, 40])
def test_labeled_graph_does_not_rebuild_edge_keys(capture_send, directed, repetitions):
    slices = 0

    class CountedEdge(tuple):
        def __getitem__(self, key):
            nonlocal slices
            if key == slice(None, 2):
                slices += 1
            return super().__getitem__(key)

    seed = [(0, 0), (0, 1), (1, 0), (1, 2), (2, 2)]
    raw = seed * repetitions
    labels = {i: "label-{}".format(i) for i in range(len(raw))}
    unique = seed if directed else [seed[i] for i in [0, 1, 3, 4]]
    positions = [0, 1, 2, 3, 4] if directed else [0, 1, 3, 4]
    sent = capture_send(
        lambda client: client.graph(
            iter(CountedEdge(edge) for edge in raw),
            edgeLabels=labels,
            opts={"directed": directed},
        )
    )
    work = slices
    edges = sent["payload"]["data"][0]["content"]["edges"]
    assert [(e["source"], e["target"], e["label"]) for e in edges] == [
        (source, target, labels[position])
        for (source, target), position in zip(unique, positions)
    ]
    assert 0 < work <= len(raw) + len(unique)


@pytest.mark.parametrize("directed", [False, True])
@pytest.mark.parametrize("generator", [False, True])
@pytest.mark.parametrize("mode", ["none", "input", "unique", "mapping", "indexed"])
def test_graph_label_modes_preserve_input_order(
    capture_send, directed, generator, mode
):
    raw = [(1, 0), (0, 1), (1, 0), (1, 2), (2, 2)]
    unique = [raw[i] for i in ([0, 1, 3, 4] if directed else [0, 3, 4])]
    positions = [0, 1, 3, 4] if directed else [0, 3, 4]
    values = ["first", "reverse", "discarded", "next", "loop"]

    class IndexedLabels:
        def __len__(self):
            return len(values)

        def __getitem__(self, index):
            return values[index]

        def __iter__(self):
            raise AssertionError("labels must be indexed, not iterated")

    labels = {
        "none": None,
        "input": values,
        "unique": [values[i] for i in positions],
        "mapping": dict(enumerate(values)),
        "indexed": IndexedLabels(),
    }[mode]
    sent = capture_send(
        lambda client: client.graph(
            iter(raw) if generator else raw,
            edgeLabels=labels,
            opts={"directed": directed},
        )
    )
    actual = sent["payload"]["data"][0]["content"]["edges"]
    expected_labels = (
        ["{}-{}".format(u, v) for u, v in unique]
        if mode == "none"
        else [values[i] for i in positions]
    )
    assert [(e["source"], e["target"], e["label"]) for e in actual] == [
        (source, target, label)
        for (source, target), label in zip(unique, expected_labels)
    ]
    assert raw == [(1, 0), (0, 1), (1, 0), (1, 2), (2, 2)]
    assert values == ["first", "reverse", "discarded", "next", "loop"]
