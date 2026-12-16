package tunnel

import "testing"

func TestDroppedAddsUpAcrossTunnels(t *testing.T) {
	total := uint64(0)
	c := &Client{cfg: Config{Dropped: func(_ string, n uint64) { total += n }}}
	older, newer := &session{c: c}, &session{c: c}
	for i, step := range []struct {
		from  *session
		count map[string]uint64
		want  uint64
	}{
		{older, map[string]uint64{"r": 0}, 0},
		{older, map[string]uint64{"r": 3}, 3},
		{older, map[string]uint64{"r": 3}, 3},
		{newer, map[string]uint64{"r": 2}, 5},
		{older, map[string]uint64{"r": 4}, 6}, // draining after a renewal
		{newer, nil, 6},                       // withdrawn
		{newer, map[string]uint64{"r": 2}, 8},
		{newer, map[string]uint64{"r": 1}, 9}, // withdrawn and sent again between reports
	} {
		step.from.countDropped(step.count)
		if total != step.want {
			t.Fatalf("step %d: %d dropped, want %d", i, total, step.want)
		}
	}
}
