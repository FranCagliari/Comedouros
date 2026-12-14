from config import *
import sensor_reflexivo as sr
import time
import leitor_fonkan as rfid
import pandas as pd
import motor
import balanca as bl
import numpy as np
import botoes_manual as btm
import notificacoes as nt 
import traceback
from verificar_intervalo_alimentacao import verificar_intervalo_alimentacao


def calcular_racao(tipo, valor, peso_animal):
    """Kg de racao a despejar, ou None se o cadastro estiver invalido.
    tipo "percentual": valor e a % do peso do animal (ex: 2 = 2% do peso).
    Qualquer outro tipo ("fixo"): valor ja e a quantidade em kg."""
    valor = pd.to_numeric(valor, errors='coerce')
    if pd.isna(valor) or valor <= 0:
        return None
    if str(tipo).strip().lower() == 'percentual':
        peso_animal = pd.to_numeric(peso_animal, errors='coerce')
        if pd.isna(peso_animal) or peso_animal <= 0:
            return None
        return round(float(peso_animal) * float(valor) / 100, 3)
    return float(valor)

def calcular_limiar_pesagem(peso_racao):
    """Peso (kg) em que a balanca para de despejar: quantidade do CSV menos DESCONTO_PESAGEM_KG.
    Compensa a racao que ainda cai depois do motor parar. Nunca fica negativo."""
    return round(max(float(peso_racao) - DESCONTO_PESAGEM_KG, 0.0), 3)

class SistemaCocho:
    def __init__(self):
        self.leitor_rfid = None
        self.tag_info = None
        self.relatorio_csv = None
        #timer da recalibracao de cada balanca: reinicia a cada presenca detectada
        self.ultima_presenca = {num: time.monotonic() for num in BALANCAS}


        

    def configurar_cocho(self):
        try:
            sr.setup_gpio() # setando gpios do sensor
            btm.setup_botoes() 
            self.leitor_rfid = rfid.iniciar_leitor()
            self.tag_info = pd.read_csv(TAG_INFO_CSV)
            self.relatorio_csv = pd.read_csv(LOCAL_RELATORIO_CSV)
            motor.setup_todos_os_motores()
            motor._definir_estado_normal(2, "horario", 255)
            time.sleep(1)
            motor._definir_estado_normal(2, "parado", 0)
            for num, config in BALANCAS.items():
                bl.setup_balanca(config["DT"], config["SCK"])
                bl.calibrar_balanca(num)    

        except Exception as e:
            print(f"erro na configuração do sistema: {e}")

    def marcar_presenca(self, num_balanca=None):
        """reinicia o timer de recalibracao de uma balanca (ou de todas, se nenhuma for informada)."""
        agora = time.monotonic()
        balancas = BALANCAS.keys() if num_balanca is None else [num_balanca]
        for num in balancas:
            self.ultima_presenca[num] = agora

    def _tempo_para_retarar(self, num_balanca):
        """Segundos sem presenca antes de retarar: balanca 2 usa TEMPO_RETARAR_BALANCA_2, as demais TEMPO_SEM_PRESENCA_RECALIBRAR."""
        if num_balanca == 2:
            return TEMPO_RETARAR_BALANCA_2
        return TEMPO_SEM_PRESENCA_RECALIBRAR

    def recalibrar_balanca_sem_presenca(self):
        """Retara cada balanca depois do seu tempo sem presenca nos sensores.
        Qualquer presenca reinicia a contagem de todas, para nunca tirar a tara com animal em cima.
        Durante um ciclo de alimentacao o loop principal esta parado em executar_um_ciclo, entao nao retara."""

        if sr.sensor_tem_presenca('1') or sr.sensor_tem_presenca('2'):
            self.marcar_presenca()
            return

        agora = time.monotonic()
        for num in BALANCAS.keys():
            if agora - self.ultima_presenca[num] < self._tempo_para_retarar(num):
                continue
            try:
                tara = bl.retarar_balanca(num)
                if (not sr.sensor_tem_presenca('1')) and (not sr.sensor_tem_presenca('2')):
                    bl.salvar_tara(num, tara)
                    print(f'tara da balança{num} foi salva')
                else:
                    print(f'presenca detectada durante a recalibracao da balanca {num}, tara descartada')
            except (TimeoutError, ValueError, RuntimeError) as erro:
                print(f"Falha ao recalibrar a balanca {num}: {erro}")
            self.marcar_presenca(num) #proxima recalibracao desta balanca so depois de mais um intervalo sem presenca

    def salvar_peso_animal(self, tag, peso):
        """
        Substitui o peso do animal no tag_info.csv pela medição do ciclo (a mesma enviada ao Sheets).
        Pesos -1 (medição descartada) e -2 (animal bloqueado) não são válidos: mantém o último peso válido.
        """
        if peso is None or pd.isna(peso) or peso <= 0:
            print(f"peso {peso} inválido para a tag {tag}; mantendo o último peso válido")
            return
        self.tag_info = pd.read_csv(TAG_INFO_CSV) #relê para não sobrescrever um cadastro feito pelo site durante o ciclo
        self.tag_info.loc[self.tag_info['tag_id'] == tag, 'peso'] = round(peso, 3)
        self.tag_info.to_csv(TAG_INFO_CSV, index=False)

    def print_pesos_reais(self):
        peso1, bruto1 = bl.ler_peso(1)
        peso2, bruto2 = bl.ler_peso(2)
        peso1_log = f"{peso1:.3f} kg" if peso1 is not None else "ERRO"
        peso2_log = f"{peso2:.3f} kg" if peso2 is not None else "ERRO"
        print(
            f"[BALANCAS] Balança 1: {peso1_log} (bruto: {bruto1}) | "
            f"Balança 2: {peso2_log} (bruto: {bruto2})"
        )

    def _aguardar_retorno_animal(self):
        """Espera o animal voltar ao sensor antes de encerrar a alimentação."""
        inicio_espera = time.monotonic()

        print(
            f"Animal saiu do sensor; aguardando retorno por "
            f"{TEMPO_ESPERA_RETORNO_ANIMAL} segundos."
        )

        while time.monotonic() - inicio_espera < TEMPO_ESPERA_RETORNO_ANIMAL:
            if sr.confirmar_presenca_sensor('1'):
                print("Animal retornou ao sensor; continuando a alimentação.")
                return True
            time.sleep(SENSOR_1_POLL_INTERVAL)

        print("Tempo de retorno esgotado; finalizando a alimentação.")
        return False

    def executar_um_ciclo(self):        
        """
        Roda apenas UMA vez o ciclo completo de um animal.
        Retorna um dicionário com o que aconteceu para o main.py.
        """

        tag = nome_animal = saida = peso_racao_despejada = minutos = segundos = peso_animal_atual = 0
        peso_animal_buffer = []
        peso_racao_despejada = 0
        entrada = time.ctime()
        inicio = time.monotonic()

        self.print_pesos_reais()
        
        try:

            self.tag_info = pd.read_csv(TAG_INFO_CSV)

            while sr.confirmar_presenca_sensor('1'): #começa confirmando a presença do animal

                tag = rfid.normalizar_tag_id(
                    rfid.ler_tags(
                        self.leitor_rfid,
                        timeout=5,
                        tags_ignoradas=TAGS_RFID_IGNORADAS,
                    )
                )  # tenta ler o RFID enquanto o animal estiver presente

                if tag: #se achou o rfid
                    print(f"tag lida: {tag}")

                    if tag in self.tag_info['tag_id'].values: #vê se a tag ta no .csv
                        nome_animal = self.tag_info.loc[
                            self.tag_info['tag_id'] == tag, 'nome'
                        ].values[0]

                        if verificar_intervalo_alimentacao(tag, LOCAL_RELATORIO_CSV):
                            print(
                                f"Tag {tag} bloqueada: já se alimentou "
                                "nas últimas 24 horas."
                            )
                            nt.notificar_bloqueio_alimentacao(tag)
                            sr.aguardar_sensor_livre('1')

                            saida = time.ctime()
                            segundos_no_cocho = time.monotonic() - inicio
                            minutos = int(segundos_no_cocho // 60)
                            segundos = int(segundos_no_cocho % 60)
                            return {
                                'tag_id': tag,
                                'nome': nome_animal,
                                'hora_entrada': entrada,
                                'hora_saida': saida,
                                'tempo_cocho': (
                                    f"{minutos}m {segundos:02d}s"
                                    if minutos != 0 or segundos != 0 else 0
                                ),
                                'peso_animal': -2,
                                'peso_racao': 0
                            }

                        ##TELEGRAM  ALERTA
                        nt.notificar_subida_animal(tag)

                        peso_animal_anterior = self.tag_info.loc[self.tag_info['tag_id'] == tag, 'peso'].values[0]
                        tipo_racao = self.tag_info.loc[self.tag_info['tag_id'] == tag, 'tipo'].values[0]
                        peso_racao = calcular_racao(
                            tipo_racao,
                            self.tag_info.loc[self.tag_info['tag_id'] == tag, 'valor'].values[0],
                            peso_animal_anterior,
                        )  # kg de ração a despejar
                        if peso_racao is None:
                            print(
                                f"Quantidade de racao invalida para a tag {tag} "
                                f"(tipo {tipo_racao}, peso {peso_animal_anterior}); ciclo cancelado."
                            )
                            sr.aguardar_sensor_livre('1')
                            return None

                        print(f"tag encontrada, o animal {nome_animal} vai comer {peso_racao}kg de ração hoje!")

                        # A balanca para DESCONTO_PESAGEM_KG antes do valor do CSV (ex: CSV 0.300 kg -> para em 0.290 kg)
                        limiar_racao = calcular_limiar_pesagem(peso_racao)
                        print(f"limiar da balança: {limiar_racao}kg (desconto de {DESCONTO_PESAGEM_KG}kg)")

                        #começa a rodar o motor e ler balanca 3. ALIMENTAÇÃO (Motor/Balança)
                        peso_racao_despejada = 0 #evita NameError se a primeira leitura da balanca falhar
                        while True:
                            self.print_pesos_reais()

                            if not sr.confirmar_presenca_sensor('1'):
                                motor._definir_estado_normal(1, "parado", 0)
                                if not self._aguardar_retorno_animal():
                                    break

                            peso1, _ = bl.ler_peso(1)
                            if peso1 is not None:
                                peso_racao_despejada = peso1
                                print(f'lendo peso despejado {peso_racao_despejada}')
                                if peso_racao_despejada > limiar_racao:
                                    print(f'{peso_racao_despejada} > {limiar_racao}')
                                    break
                            if peso_racao_despejada > (FRACAO_INICIO_PULSOS * limiar_racao):
                                #perto da meta: pulsos curtos para nao passar do peso
                                print(f'{peso_racao_despejada} > {FRACAO_INICIO_PULSOS}* {limiar_racao}, pulsando motor')
                                motor._definir_estado_normal(1, "horario", VELOCIDADE_PULSO)
                                time.sleep(TEMPO_PULSO_LIGADO)
                                motor._definir_estado_normal(1, "parado", 0)
                                time.sleep(TEMPO_PULSO_DESLIGADO) #espera a racao assentar antes da proxima leitura
                            else:
                                motor._definir_estado_normal(1,"horario", 200)


                        motor._definir_estado_normal(1, "parado", 0) 

                        motor._definir_estado_normal(2, "horario", 255)

                        for _ in range(10):
                            self.print_pesos_reais()
                            peso2,_ = bl.ler_peso(2)
                            if peso2 is not None:
                                peso_animal_buffer.append(peso2)

                        if len(peso_animal_buffer) >= 3:
                            peso_animal_atual = np.median(peso_animal_buffer)
                            if pd.notna(peso_animal_anterior) and peso_animal_anterior > 0 and abs(peso_animal_atual - peso_animal_anterior) / peso_animal_anterior > 0.20:
                                print(f'peso medido {peso_animal_atual:.1f} desviou >20% de {peso_animal_anterior:.1f}, descartando')
                                peso_animal_atual = -1
                        else:
                            print('poucas leituras validas da balanca 2, usando peso anterior')
                            peso_animal_atual = -1

                        time.sleep(7)
                        motor._definir_estado_normal(2, "parado", 0)

                        sr.aguardar_sensor_livre('1')
                        saida = time.ctime()
                        fim = time.monotonic()
                        segundos_no_cocho = fim - inicio
                        minutos = int(segundos_no_cocho // 60)
                        segundos = int(segundos_no_cocho % 60)
                        break

                    elif tag:
                        print(
                            f"Tag {tag} não foi encontrada no sistema csv; "
                            "aguardando uma tag cadastrada."
                        )
                        continue
        except Exception as e:
            print(f"Erro no sistema principal: {e}")
            traceback.print_exc()
            return None

        if not tag:
            return None

        return {
            'tag_id': tag,
            'nome': nome_animal,
            'hora_entrada' : entrada,
            'hora_saida' : saida,
            'tempo_cocho' : f"{minutos}m {segundos:02d}s" if minutos != 0 or segundos != 0 else 0,
            'peso_animal' : round(peso_animal_atual, 3),
            'peso_racao' : round(peso_racao_despejada, 3)
        }

if __name__ == "__main__":
    try:
        sistemaCocho = SistemaCocho()
        print("\nIniciando o teste da função principal()... Pressione Ctrl+C para sair.")
        print("-" * 40)
        sistemaCocho.configurar_cocho()
        while True:
            resposta = sistemaCocho.executar_um_ciclo()
            if resposta is not None:
                print(resposta)               
            time.sleep(1)

    except KeyboardInterrupt:
        print("\nPrograma encerrado pelo usuário.")
    finally:
        sr.GPIO.cleanup()
        print("Configurações da GPIO limpas.")
