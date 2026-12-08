.PHONY: up down migrate test reseed smoke clean lab-up lab-down lab-migrate lab-reseed lab-test

up:
	docker compose up -d --build

down:
	docker compose down

migrate:
	docker compose exec api alembic upgrade head

test:
	docker compose exec api pytest /app/tests

reseed:
	docker compose exec api python /app/scripts/seed.py

smoke:
	docker compose exec api python /app/scripts/smoke_automation.py

clean:
	docker compose down -v

lab-up:
	docker compose -f docker-compose.lab.yml --env-file .env.lab up -d --build

lab-down:
	docker compose -f docker-compose.lab.yml --env-file .env.lab down

lab-migrate:
	docker compose -f docker-compose.lab.yml --env-file .env.lab exec api alembic upgrade head

lab-reseed:
	docker compose -f docker-compose.lab.yml --env-file .env.lab exec api python /app/scripts/seed.py

lab-test:
	docker compose -f docker-compose.lab.yml --env-file .env.lab exec api pytest /app/tests
