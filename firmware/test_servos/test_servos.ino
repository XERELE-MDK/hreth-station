// HRETH-TECH - test des servomoteurs pan / tilt sur ESP32 DevKit, sans le Pi
// Bibliothèque : « ESP32Servo » (Kevin Harrington)
//
// Câblage (les mêmes broches que le firmware hreth_esp32) :
//   servo du bas (pan, rotation)      : orange -> D18, rouge -> VIN (5 V de l'USB), marron -> GND
//   servo du haut (tilt, inclinaison) : orange -> D19, rouge -> VIN, marron -> GND
// Ne pas alimenter un servo par une broche GPIO (3,3 V, 20 mA au plus) ; éviter D12 (broche de démarrage).
//
// Moniteur série à 115200 bauds, fin de ligne « Nouvelle ligne » :
//   p90  -> pan à 90°      t60 -> tilt à 60°      c -> centre      s -> balayage marche / arrêt

#include <ESP32Servo.h>

const int PIN_PAN  = 18;
const int PIN_TILT = 19;
const bool TILT_BRANCHE = false;   // mettre true quand le servo du tilt est rebranché

// Limites : les mêmes que le firmware et que [servos] dans station.ini
const int PAN_MIN  = 0,  PAN_MAX  = 180;
const int TILT_MIN = 20, TILT_MAX = 140;

const int PAN_POS[]  = {30, 60, 90, 120, 150};
const int TILT_POS[] = {70, 100};
const int N_PAN  = sizeof(PAN_POS) / sizeof(PAN_POS[0]);
const int N_TILT = sizeof(TILT_POS) / sizeof(TILT_POS[0]);
const unsigned long PAUSE_MS = 2000;

Servo servoPan, servoTilt;
int panActuel = 90, tiltActuel = 90;
bool balayage = false;             // au démarrage : immobile, on teste à la main d'abord

// Déplacement doux (2° toutes les 15 ms) : évite les pics de courant qui font redémarrer l'ESP32
void allerA(Servo &s, int &actuel, int cible, int mini, int maxi, bool branche) {
  cible = constrain(cible, mini, maxi);
  if (!branche) { actuel = cible; return; }
  while (actuel != cible) {
    actuel += (cible > actuel) ? min(2, cible - actuel) : -min(2, actuel - cible);
    s.write(actuel);
    delay(15);
  }
}

void pan(int v)  { allerA(servoPan, panActuel, v, PAN_MIN, PAN_MAX, true); }
void tilt(int v) { allerA(servoTilt, tiltActuel, v, TILT_MIN, TILT_MAX, TILT_BRANCHE); }

void afficherEtat() {
  Serial.printf("PAN=%d TILT=%d%s BALAYAGE=%s\n", panActuel, tiltActuel,
                TILT_BRANCHE ? "" : " (tilt non branché)", balayage ? "oui" : "non");
}

void lireCommande() {
  if (!Serial.available()) return;
  String cmd = Serial.readStringUntil('\n');
  cmd.trim();
  if (cmd.length() == 0) return;
  char c = tolower(cmd.charAt(0));
  int val = cmd.substring(1).toInt();
  if (c == 'p')      { balayage = false; pan(val); }
  else if (c == 't') { balayage = false; tilt(val); }
  else if (c == 'c') { balayage = false; pan(90); tilt(80); }
  else if (c == 's') { balayage = !balayage; }
  else { Serial.println("Commandes : p90, t60, c, s"); return; }
  afficherEtat();
}

void attendre(unsigned long ms) {
  unsigned long t0 = millis();
  while (millis() - t0 < ms && balayage) lireCommande();
}

void setup() {
  Serial.begin(115200);
  Serial.setTimeout(50);
  servoPan.setPeriodHertz(50);                 // servos standard : 50 Hz
  servoPan.attach(PIN_PAN, 500, 2400);         // 0,5 ms = 0°, 2,4 ms = 180°
  servoPan.write(panActuel);
  if (TILT_BRANCHE) {
    servoTilt.setPeriodHertz(50);
    servoTilt.attach(PIN_TILT, 500, 2400);
    servoTilt.write(tiltActuel);
  }
  delay(500);
  Serial.println("Pret. Pan sur D18, tilt sur D19. Commandes : p90, t60, c (centre), s (balayage)");
  afficherEtat();
}

void loop() {
  lireCommande();
  if (!balayage) return;
  for (int i = 0; i < N_TILT && balayage; i++) {
    tilt(TILT_POS[i]);
    for (int j = 0; j < N_PAN && balayage; j++) {
      int k = (i % 2 == 0) ? j : N_PAN - 1 - j;   // serpentin : pas de grand retour brusque
      pan(PAN_POS[k]);
      Serial.printf("POSITION %d %d\n", panActuel, tiltActuel);
      attendre(PAUSE_MS);
    }
  }
}
