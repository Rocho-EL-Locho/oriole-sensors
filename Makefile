PREFIX ?= /usr
DESTDIR ?=
LIBDIR = $(DESTDIR)$(PREFIX)/lib/oriole-sensors
UNITDIR = $(DESTDIR)$(PREFIX)/lib/systemd/system

install:
	install -Dm755 -t $(LIBDIR) src/oriole-sensors src/oriole-sensors-prepare src/usf.py
	install -Dm644 -t $(LIBDIR) src/flatbuf.py src/ambient_light.py
	install -Dm644 -t $(UNITDIR) systemd/oriole-sensors.service systemd/oriole-sensors-prepare.service
	install -d $(DESTDIR)$(PREFIX)/bin
	ln -sf ../lib/oriole-sensors/usf.py $(DESTDIR)$(PREFIX)/bin/oriole-usf

check:
	python3 -W ignore tests/test_usf.py
	python3 -W ignore tests/test_service.py

.PHONY: install check
