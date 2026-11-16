"""Stable, unique, human-friendly agent names. Deterministic from the agent id, so names survive restarts."""
import hashlib

NAMES = """Ada Alan Grace Linus Ken Dennis Barbara Edsger Donald Margaret Tim Vint Radia Frances Hedy Katherine Dorothy
Mary Annie Evelyn Jean Betty Kathleen Ruth Joan Sophie Lynn Anita Shafi Leslie Butler Niklaus Bjarne Guido James Larry
Rob Brian Bill Ward Ivan Douglas Alto Seymour Marvin John Claude Norbert Herbert Allen Judea Yoshua Geoffrey Yann Fei
Andrew Daphne Cynthia Shirley Lisa Mae Maya Nina Omar Priya Ravi Sana Tariq Uma Vikram Wen Xiu Yara Zane Aiko Bao Chen
Dara Elif Farah Goran Hana Ines Jonas Kenji Lena Mateo Noor Oskar Paz Quinn Rosa Soren Tomas Ula Vera Wyatt Ximena Yusuf
Zara Amir Bianca Caio Daria Emre Freya Gael Hugo Ilse Jari Kaia Luca Mira Nils Orla Pablo Rhea Selma Teo Una Valo Wren
Ayla Bruno Cleo Dmitri Esme Felix Gwen Hamid Isla Jude Kofi Leah Milo Nadia Otto Pia Rafael Saoirse Theo Umar Vida Wanda
Arjun Beatriz Cyrus Delia Ezra Fiona Gideon Halle Ivo Juno Kian Lorna Marco Neha Odin Petra Rumi Stella Tobias Ulla Viggo
Asha Bodhi Calla Dante Eira Faye Gus Harper Imani Jasper Keira Lars Mina Nico Opal Perrin Reza Sage Tessa Ugo Vale Willa
Anouk Boris Carys Dov Enzo Flora Greta Henrik Iris Joaquin Kalani Liv Malik Nell Olin Penny Ronan Sibyl Thea Uri Veda Yosef""".split()


def assign_names(agent_ids: list[str], overrides: dict[str, str]) -> dict[str, str]:
    # if a remembered name now collides with an explicit override, the remembered one is dropped and reassigned
    out: dict[str, str] = {}
    taken: set[str] = set()
    for aid, n in overrides.items():
        if n not in taken:
            out[aid] = n
            taken.add(n)
    for aid in sorted(agent_ids):
        if aid in out:
            continue
        i = int(hashlib.sha1(aid.encode()).hexdigest(), 16) % len(NAMES)
        for k in range(len(NAMES)):
            n = NAMES[(i + k) % len(NAMES)]
            if n not in taken:
                break
        else:
            n = f"{NAMES[i]}-{aid[:4]}"
        taken.add(n)
        out[aid] = n
    return out
