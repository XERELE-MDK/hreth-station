// HRETH-TECH – programme de l'ESP32, le contrôleur matériel de la station.
//
// Rôle :
//  - dormir (sommeil profond) et se réveiller toutes les 15 min pour mesurer température et
//    humidité (DHT22), gardées dans la mémoire RTC (96 mesures = 24 h) ;
//  - une fois par jour (10:00), allumer le Raspberry Pi par le relais, puis répondre à ses
//    commandes sur la liaison série : météo, position des servos, heure, « terminé » ;
//  - couper le Pi 25 s après « terminé », ou au bout de 8 min s'il ne répond plus ;
//  - mode maintenance (pilotage depuis le site) : chaque {"cmd":"maintenance"} ou {"cmd":"servo"}
//    repousse la coupure de 5 min, 2 h au plus. L'agent du Pi l'envoie tant que le site est ouvert ;
//  - réveil par le fil « terminé » (GPIO27) : une impulsion COURTE (< 0,5 s) du Pi réveille l'ESP32
//    endormi et le met à l'écoute ; une impulsion LONGUE (≥ 0,5 s) pendant le cycle veut dire « terminé ».
//
// Liaison série avec le Pi : une commande JSON par ligne, une réponse JSON par ligne.
//   {"cmd":"bonjour"}                 -> {"ok":true,"version":"1.0",...}
//   {"cmd":"heure","epoch":1764324000} -> {"ok":true}   (le Pi donne l'heure exacte de la DS3231)
//   {"cmd":"meteo"}                   -> {"ok":true,"mesures":[{"il_y_a_s":900,"t":27.4,"h":81.0},...],"actuelle":{...}}
//   {"cmd":"servo","pan":90,"tilt":60} -> {"ok":true,"pan":90,"tilt":60}
//   {"cmd":"maintenance"}             -> {"ok":true,"reste_s":300}
//   {"cmd":"termine"}                 -> {"ok":true,"coupure_dans_s":25}
// Les lignes qui ne commencent pas par « { » sont des messages de débogage, ignorés par le Pi.
//
// Carte : « ESP32 Dev Module » (cœur esp32 3.x). Bibliothèques : « DHT sensor library »
// (Adafruit) et « ESP32Servo ». Broches et réglages : à vérifier sur votre montage.

#include <Arduino.h>
#include <DHT.h>
#include <ESP32Servo.h>
#include <sys/time.h>
#include <time.h>
#include "esp_sleep.h"
#include "driver/rtc_io.h"

const char *VERSION = "1.1";

// ---------------------------------------------------------------- broches
const int BROCHE_DHT = 4;          // DHT22 optionnel : le capteur du projet est sur le GPIO4 du Pi
const int BROCHE_SERVO_PAN = 18;   // fil orange du servo du bas (rotation)
const int BROCHE_SERVO_TILT = 19;  // fil orange du servo du haut (inclinaison)
const int BROCHE_RELAIS = 26;      // IN du module relais (coupe le 12 V du Pi et du GSM)
const int BROCHE_TERMINE = 27;     // entrée : reliée au GPIO17 du Pi
const int UART_RX = 16;            // reçoit le TX du Pi (GPIO14, broche 8, UART0)
const int UART_TX = 17;            // vers le RX du Pi (GPIO15, broche 10, UART0)
const bool RELAIS_ACTIF_HAUT = true;  // false si le module s'active à l'état bas
const bool DHT_SUR_ESP32 = false;     // true si un DHT22 est branché sur le GPIO4 de l'ESP32 (ici : sur le Pi)

// ---------------------------------------------------------------- réglages
const uint32_t INTERVALLE_MESURE_S = 15 * 60;
const uint32_t SECURITE_CYCLE_S = 8 * 60;       // le Pi est coupé quoi qu'il arrive
const uint32_t COUPURE_APRES_TERMINE_S = 25;    // le temps que le Pi s'éteigne proprement
const uint32_t MAINTENANCE_S = 5 * 60;          // chaque signe du site repousse la coupure de 5 min
const uint32_t MAINTENANCE_MAX_S = 2 * 3600;    // mais jamais plus de 2 h d'affilée (batterie)
const unsigned long TERMINE_MIN_MS = 500;       // impulsion plus courte = simple réveil, ignorée
const int HEURE_CYCLE = 10, MINUTE_CYCLE = 0;   // heure de la Mauritanie (= UTC)
const long FUSEAU_S = 0;
const int PAN_MIN = 0, PAN_MAX = 180;           // limites logicielles des servos
const int TILT_MIN = 20, TILT_MAX = 140;
const int NB_MESURES = 96;                      // 24 h à raison d'une mesure toutes les 15 min

// ---------------------------------------------------------------- mémoire RTC (garde ses valeurs en sommeil profond)
struct Mesure {
  uint32_t t;         // secondes, horloge de l'ESP32
  int16_t temp_x10;   // 274 = 27,4 °C
  uint16_t hum_x10;   // 810 = 81,0 %
};
RTC_DATA_ATTR Mesure historique[NB_MESURES];
RTC_DATA_ATTR int nb_mesures = 0;
RTC_DATA_ATTR int tete = 0;                     // prochaine case à écrire
RTC_DATA_ATTR bool heure_connue = false;
RTC_DATA_ATTR uint32_t prochaine_mesure = 0;
RTC_DATA_ATTR uint32_t prochain_cycle = 0;
RTC_DATA_ATTR uint32_t demarrages = 0;
RTC_DATA_ATTR uint32_t echecs_dht = 0;

DHT dht(BROCHE_DHT, DHT22);
HardwareSerial liaison(2);
Servo servo_pan, servo_tilt;
int pos_pan = 90, pos_tilt = 80;
bool servos_attaches = false;
bool termine = false;
unsigned long termine_ms = 0;
unsigned long debut_cycle_ms = 0, limite_ms = 0;  // coupure de sécurité (repoussée par la maintenance)

uint32_t maintenant() { return (uint32_t)time(nullptr); }

void relais(bool allume) {
  digitalWrite(BROCHE_RELAIS, (allume == RELAIS_ACTIF_HAUT) ? HIGH : LOW);
}

// ---------------------------------------------------------------- mesures
bool lire_dht(float &t, float &h) {
  for (int essai = 0; essai < 3; essai++) {     // le DHT22 rate parfois une lecture
    t = dht.readTemperature();
    h = dht.readHumidity();
    if (!isnan(t) && !isnan(h)) return true;
    delay(2100);                                 // 2 s minimum entre deux lectures
  }
  echecs_dht++;
  return false;
}

void mesurer() {
  if (!DHT_SUR_ESP32) return;
  float t, h;
  if (!lire_dht(t, h)) {
    Serial.println("# DHT22 : lecture impossible");
    return;
  }
  historique[tete] = {maintenant(), (int16_t)lroundf(t * 10), (uint16_t)lroundf(h * 10)};
  tete = (tete + 1) % NB_MESURES;
  if (nb_mesures < NB_MESURES) nb_mesures++;
  Serial.printf("# mesure %.1f C %.1f %%\n", t, h);
}

// ---------------------------------------------------------------- servos
int borner(int v, int mini, int maxi) { return v < mini ? mini : (v > maxi ? maxi : v); }

void deplacer(Servo &s, int &actuel, int cible) {
  // Mouvement progressif : évite les à-coups qui font chuter la tension.
  while (actuel != cible) {
    actuel += (cible > actuel) ? min(2, cible - actuel) : -min(2, actuel - cible);
    s.write(actuel);
    delay(15);
  }
}

void viser(int pan, int tilt) {
  if (!servos_attaches) {
    servo_pan.setPeriodHertz(50);
    servo_tilt.setPeriodHertz(50);
    servo_pan.attach(BROCHE_SERVO_PAN, 500, 2400);
    servo_tilt.attach(BROCHE_SERVO_TILT, 500, 2400);
    servos_attaches = true;
  }
  deplacer(servo_pan, pos_pan, borner(pan, PAN_MIN, PAN_MAX));
  deplacer(servo_tilt, pos_tilt, borner(tilt, TILT_MIN, TILT_MAX));
}

// ---------------------------------------------------------------- lecture des commandes JSON (simple)
String texte_de(const String &ligne, const char *cle) {
  int i = ligne.indexOf(String("\"") + cle + "\"");
  if (i < 0) return "";
  i = ligne.indexOf(':', i);
  int debut = ligne.indexOf('"', i + 1);
  int fin = ligne.indexOf('"', debut + 1);
  return (i < 0 || debut < 0 || fin < 0) ? "" : ligne.substring(debut + 1, fin);
}

bool entier_de(const String &ligne, const char *cle, long long &valeur) {
  int i = ligne.indexOf(String("\"") + cle + "\"");
  if (i < 0) return false;
  i = ligne.indexOf(':', i);
  if (i < 0) return false;
  valeur = strtoll(ligne.c_str() + i + 1, nullptr, 10);
  return true;
}

// ---------------------------------------------------------------- réponses
unsigned long reste_ms() { long r = (long)(limite_ms - millis()); return r > 0 ? (unsigned long)r : 0; }

void prolonger() {
  // Le site est ouvert : repousser la coupure, sans dépasser MAINTENANCE_MAX_S depuis le début.
  unsigned long voulu = millis() + MAINTENANCE_S * 1000UL;
  unsigned long plafond = debut_cycle_ms + MAINTENANCE_MAX_S * 1000UL;
  if ((long)(voulu - plafond) > 0) voulu = plafond;
  if ((long)(voulu - limite_ms) > 0) limite_ms = voulu;
}

void repondre_bonjour() {
  liaison.printf("{\"ok\":true,\"version\":\"%s\",\"demarrages\":%u,\"mesures\":%d,\"echecs_dht\":%u,\"heure_connue\":%s,"
                 "\"pan\":%d,\"tilt\":%d,\"reste_s\":%lu}\n",
                 VERSION, demarrages, nb_mesures, echecs_dht, heure_connue ? "true" : "false",
                 pos_pan, pos_tilt, reste_ms() / 1000);
}

void repondre_meteo() {
  uint32_t t0 = maintenant();
  String r;
  r.reserve(64 + nb_mesures * 44);
  r += "{\"ok\":true,\"intervalle_s\":";
  r += INTERVALLE_MESURE_S;
  r += ",\"mesures\":[";
  for (int k = 0; k < nb_mesures; k++) {                 // de la plus ancienne à la plus récente
    const Mesure &m = historique[(tete - nb_mesures + k + NB_MESURES) % NB_MESURES];
    if (k) r += ',';
    r += "{\"il_y_a_s\":";
    r += (t0 >= m.t) ? (t0 - m.t) : 0;
    r += ",\"t\":";
    r += String(m.temp_x10 / 10.0, 1);
    r += ",\"h\":";
    r += String(m.hum_x10 / 10.0, 1);
    r += '}';
  }
  r += "],\"actuelle\":";
  float t, h;
  if (DHT_SUR_ESP32 && lire_dht(t, h)) {
    r += "{\"t\":" + String(t, 1) + ",\"h\":" + String(h, 1) + "}";
  } else {
    r += "null";
  }
  r += ",\"echecs_dht\":";
  r += echecs_dht;
  r += "}\n";
  liaison.print(r);
}

void planifier_cycle() {
  uint32_t t0 = maintenant();
  if (!heure_connue) {                    // sans l'heure exacte : 24 h après ce cycle
    prochain_cycle = t0 + 24 * 3600;
    return;
  }
  time_t local = (time_t)t0 + FUSEAU_S;
  struct tm tm;
  gmtime_r(&local, &tm);
  tm.tm_hour = HEURE_CYCLE;
  tm.tm_min = MINUTE_CYCLE;
  tm.tm_sec = 0;
  time_t cible = mktime(&tm) - FUSEAU_S;  // l'ESP32 est en UTC (pas de TZ)
  if (cible <= (time_t)t0 + 60) cible += 24 * 3600;
  prochain_cycle = (uint32_t)cible;
}

void regler_heure(long long epoch) {
  // L'horloge de l'ESP32 dérive en sommeil : on recale tout sur l'heure exacte du Pi.
  long long ecart = epoch - (long long)maintenant();
  struct timeval tv = {(time_t)epoch, 0};
  settimeofday(&tv, nullptr);
  for (int k = 0; k < nb_mesures; k++) {
    Mesure &m = historique[(tete - nb_mesures + k + NB_MESURES) % NB_MESURES];
    m.t = (uint32_t)((long long)m.t + ecart);
  }
  prochaine_mesure = (uint32_t)((long long)prochaine_mesure + ecart);
  heure_connue = true;
}

void traiter(const String &ligne) {
  String cmd = texte_de(ligne, "cmd");
  long long v1, v2;
  if (cmd == "bonjour") {
    repondre_bonjour();
  } else if (cmd == "heure" && entier_de(ligne, "epoch", v1) && v1 > 1700000000LL) {
    regler_heure(v1);
    liaison.println("{\"ok\":true}");
  } else if (cmd == "meteo") {
    repondre_meteo();
  } else if (cmd == "maintenance") {
    prolonger();
    liaison.printf("{\"ok\":true,\"reste_s\":%lu}\n", reste_ms() / 1000);
  } else if (cmd == "servo" && entier_de(ligne, "pan", v1) && entier_de(ligne, "tilt", v2)) {
    prolonger();
    viser((int)v1, (int)v2);
    liaison.printf("{\"ok\":true,\"pan\":%d,\"tilt\":%d}\n", pos_pan, pos_tilt);
  } else if (cmd == "termine") {
    if (!termine) { termine = true; termine_ms = millis(); }
    liaison.printf("{\"ok\":true,\"coupure_dans_s\":%u}\n", COUPURE_APRES_TERMINE_S);
  } else {
    liaison.println("{\"ok\":false,\"erreur\":\"commande inconnue ou incomplete\"}");
  }
}

// ---------------------------------------------------------------- le cycle du Pi
void cycle_pi() {
  Serial.println("# cycle : allumage du Pi");
  termine = false;
  relais(true);
  liaison.begin(115200, SERIAL_8N1, UART_RX, UART_TX);
  debut_cycle_ms = millis();
  limite_ms = debut_cycle_ms + SECURITE_CYCLE_S * 1000UL;
  unsigned long haut_depuis = 0;      // 0 = fil « terminé » à l'état bas
  String ligne;
  while (true) {
    // « terminé » par le fil : niveau haut tenu au moins TERMINE_MIN_MS (une impulsion courte = réveil)
    if (digitalRead(BROCHE_TERMINE) == HIGH) {
      if (!haut_depuis) haut_depuis = millis() | 1;
      if (!termine && millis() - haut_depuis >= TERMINE_MIN_MS) {
        termine = true;
        termine_ms = millis();
        Serial.println("# cycle : « terminé » reçu par le fil");
      }
    } else {
      haut_depuis = 0;
    }
    if (termine && millis() - termine_ms >= COUPURE_APRES_TERMINE_S * 1000UL) break;
    if (!termine && (long)(millis() - limite_ms) >= 0) {
      Serial.println("# cycle : délai de sécurité atteint, coupure");
      break;
    }
    while (liaison.available()) {
      char c = (char)liaison.read();
      if (c == '\n') {
        ligne.trim();
        if (ligne.length()) traiter(ligne);
        ligne = "";
      } else if (ligne.length() < 300) {
        ligne += c;
      }
    }
    if (maintenant() >= prochaine_mesure) {                  // on continue à mesurer pendant le cycle
      mesurer();
      prochaine_mesure = maintenant() + INTERVALLE_MESURE_S;
    }
    delay(10);
  }
  relais(false);
  if (servos_attaches) {
    servo_pan.detach();
    servo_tilt.detach();
    servos_attaches = false;
  }
  liaison.end();
  planifier_cycle();
  Serial.println("# cycle : Pi coupé");
}

void dormir() {
  uint32_t t0 = maintenant();
  uint32_t reveil = min(prochaine_mesure, prochain_cycle);
  uint32_t secondes = (reveil > t0 + 5) ? reveil - t0 : 5;
  Serial.printf("# sommeil %u s\n", secondes);
  Serial.flush();
  esp_sleep_enable_timer_wakeup((uint64_t)secondes * 1000000ULL);
  // Réveil aussi par le fil « terminé » : le Pi allumé (sur le banc, ou pour le pilotage) envoie une impulsion
  rtc_gpio_pullup_dis((gpio_num_t)BROCHE_TERMINE);
  rtc_gpio_pulldown_en((gpio_num_t)BROCHE_TERMINE);
  esp_sleep_enable_ext0_wakeup((gpio_num_t)BROCHE_TERMINE, 1);
  esp_deep_sleep_start();
}

void setup() {
  Serial.begin(115200);                 // USB : messages de débogage
  pinMode(BROCHE_RELAIS, OUTPUT);
  relais(false);
  pinMode(BROCHE_TERMINE, INPUT_PULLDOWN);
  if (DHT_SUR_ESP32) dht.begin();
  demarrages++;

  if (esp_sleep_get_wakeup_cause() == ESP_SLEEP_WAKEUP_UNDEFINED) {
    // Mise sous tension ou reset : on repart de zéro et on fait un cycle tout de suite
    // (pratique sur le terrain : brancher la batterie = premier cycle de vérification).
    nb_mesures = 0;
    tete = 0;
    heure_connue = false;
    prochaine_mesure = maintenant();
    prochain_cycle = maintenant();
    if (DHT_SUR_ESP32) delay(2000);      // le DHT22 a besoin de 2 s après sa mise sous tension
  }
  if (maintenant() >= prochaine_mesure) {
    mesurer();
    prochaine_mesure = maintenant() + INTERVALLE_MESURE_S;
  }
  if (esp_sleep_get_wakeup_cause() == ESP_SLEEP_WAKEUP_EXT0) {
    Serial.println("# réveil par le Pi (fil GPIO27) : à l'écoute");
    cycle_pi();
  } else if (maintenant() >= prochain_cycle) {
    cycle_pi();
  }
  dormir();
}

void loop() {}                           // jamais atteint : setup() finit en sommeil profond
